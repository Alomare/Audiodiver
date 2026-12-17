"""The editor session behind the UI: one open project, edited through small operations that autosave and can be
undone, plus background jobs (game loading, builds, patch imports). The HTTP server (server.py) is a thin layer over
this, so everything here is testable without a browser.
"""
import collections
from dataclasses import asdict, replace
import copy
import csv
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
import zlib
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from . import hd1_build, i18n, wem
from .errors import os_error, plain  # noqa: F401 (server.py takes them from here too)
from .i18n import N_, ntr, tr  # noqa: F401 (ntr: for the messages with a count)
from .index import AudioIndex, CACHE_DIR
from .radio import FAMILIES
from .project import FADE_MS, GAIN_DB, OBSIDIAN_ID, TABS, Addition, Project, ProjectFormatError, Replacement, TextEdit, author_list, tab_list, write_whole

log = logging.getLogger("audiodiver")
LOG_FILE = CACHE_DIR / "logs" / "core.log"
MIN_TRIM_MS = 10  # the shortest stretch of a file new audio can play (trim_set)
SETTINGS_FILE = CACHE_DIR / "settings.json"  # the core's own settings: where the game is
AUDIO_TYPES = {".wav", ".flac", ".mp3", ".ogg", ".opus", ".m4a", ".aac", ".aif", ".aiff", ".wma", ".wem"}
UNDO_LIMIT = 200
EDIT_EXPORTS = {  # the Waveform Suite's export formats: extension, ffmpeg output arguments
    "wav24": ("wav", ["-c:a", "pcm_s24le"]),
    "wav16": ("wav", ["-c:a", "pcm_s16le"]),
    "flac": ("flac", ["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"]),
    "mp3": ("mp3", ["-c:a", "libmp3lame", "-b:a", "320k"]),
    "ogg": ("ogg", ["-c:a", "libvorbis", "-q:a", "8"]),
}
OTHER_BANKS_NAMED = 3  # the banks a line about a mod's other changes names, before "and 16 more"
AUTOSAVE_MAX = 30  # minutes: the longest wait Settings offers between saves


def load_settings() -> dict:
    try:
        import json
        d = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(**changes):
    import json
    d = {k: v for k, v in {**load_settings(), **changes}.items() if v is not None}
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    write_whole(SETTINGS_FILE, json.dumps(d, indent=2) + "\n")


def clean_temp(age_s: float = 3600):
    """Removes the temp folders of builds, repatches and combines that a core closed mid-job left behind (closing the
    window ends the core at once: a Dune build left 297 MB). A folder untouched for an hour is no live job's. The temp
    folder can hold hundreds of thousands of entries (listing one with 186,000 took 0.4 s), so the names are compared
    as they are listed, and the core runs this beside the game read, not before it."""
    import tempfile
    try:
        found = [Path(e.path) for e in os.scandir(tempfile.gettempdir()) if e.name.startswith("audiodiver-") and e.is_dir()]
    except OSError:
        return
    for d in found:
        try:
            if time.time() - max(f.stat().st_mtime for f in [d, *d.rglob("*")]) > age_s:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def _unsaved(e: OSError, path) -> str:
    """Why an edit, undo or redo didn't happen: the project file couldn't be written (named as the project file, not
    the hidden one beside it that write_whole writes first)."""
    why = os_error(OSError(e.errno, e.strerror, str(path)) if e.errno is not None else e)
    return tr("Nothing changed, because the project file couldn't be saved. {why}.").format(why=why)


def _now_ms() -> int:
    return int(time.time() * 1000)


class EditorError(Exception):
    """A message for the person using the app: the UI shows it as it is."""
    for_people = True


class Cancelled(Exception):
    pass




def given(path) -> bool:
    """True for a path argument that names something: a non-empty string or a Path."""
    return isinstance(path, (str, os.PathLike)) and bool(str(path).strip())


def out_folder(folder) -> Path:
    """A folder the UI chose to save into, checked before a job starts (so the dialog can stay open): a full path,
    not a file, and a folder that can be made and written to (a missing drive, a name Windows refuses, a read-only
    place are refused here, not halfway through the job)."""
    import tempfile
    if not given(folder):
        raise EditorError(tr("Choose a folder to save into"))
    f = Path(folder)
    if not f.is_absolute():
        raise EditorError(tr("{path} isn't a full path").format(path=folder))
    if f.is_file():
        raise EditorError(tr("{name} is a file. Choose a folder.").format(name=f.name))
    try:
        f.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        raise EditorError(tr("{folder} can't be written to. Choose another folder.").format(folder=f)) from None
    except OSError as e:  # "Q:\ wasn't found", "…\bad?name isn't a valid path"
        raise EditorError(os_error(e, str(f))) from None
    if not f.is_dir():  # a device name (CON, NUL) "makes" nothing
        raise EditorError(tr("{name} can't be used as a folder name. Choose another name.").format(name=f.name))
    try:
        with tempfile.TemporaryFile(dir=f):
            pass
    except OSError:
        raise EditorError(tr("{folder} can't be written to. Choose another folder.").format(folder=f)) from None
    return f


def choices(variants) -> dict[int, int]:
    """{switch group: value} as the UI sends them for a play-through or an export."""
    if variants is None:
        return {}
    if not isinstance(variants, dict):
        raise EditorError("The variants to play are pairs of a switch group and a value")
    try:
        return {int(g): int(x) for g, x in variants.items()}
    except (TypeError, ValueError, OverflowError):
        raise EditorError("The variants to play are pairs of a switch group and a value") from None


def loop_count(loops) -> int:
    """How many times a play-through or an export plays the loops the game repeats forever (the Export dialog offers
    1 to 8)."""
    try:
        n = int(loops)
    except (TypeError, ValueError, OverflowError):
        raise EditorError("The number of times is a whole number") from None
    if not 1 <= n <= 20:
        raise EditorError("Loops play 1 to 20 times")
    return n


class Job:
    """A background task the UI follows: a log, optional progress (done of total, what it is on) and a cancel flag
    the task checks between steps."""

    def __init__(self, kind, title=""):
        self.id, self.kind, self.title = uuid.uuid4().hex[:8], kind, title
        self.state, self.log, self.result, self.error = "running", [], None, None
        self.started, self.ended = time.time(), None
        self.done, self.total, self.doing = 0, 0, ""
        self.cancel_requested = False
        self.prefix = ""  # put before what it is on: the mod a job of several mods is on ("2 of 5, Name: ")

    def say(self, *parts):
        self.log.append(" ".join(str(p) for p in parts))

    def check(self):
        if self.cancel_requested:
            raise Cancelled()

    def step(self, doing, done=None):
        """Reports what the job is on now (done: steps finished so far) and stops here if it was cancelled."""
        self.check()
        self.doing = f"{self.prefix}{doing}"
        if done is not None:
            self.done = done

    def to_json(self):
        return {"id": self.id, "kind": self.kind, "title": self.title, "state": self.state, "log": self.log[-200:],
                "result": self.result, "error": self.error, "done": self.done, "total": self.total,
                "doing": self.doing, "seconds": round((self.ended or time.time()) - self.started, 1)}


class Session:
    def __init__(self, load=True):
        self.lock = threading.RLock()
        self.ix: AudioIndex | None = None
        self.catalog = None
        self.lib = None  # library.Library: the Index and All Archives
        self.hd1 = None  # hd1.Hd1: Helldivers 1 in the Library, when it is installed
        self.hd1_where = {"path": None, "how": None}
        # Helldivers 1 is read beside Helldivers 2, each in a thread of its own, and the window opens on Home before
        # either is done: meanwhile hd1_loading says so, and what needs it waits for _hd1_done (_await_hd1)
        self.hd1_loading = load
        self._hd1_done = threading.Event()
        if not load:
            self._hd1_done.set()
        self._hd1_lock = threading.Lock()
        self.texts = None  # strings.Texts: the game's text, read when first asked for
        self._cue_sets = {}  # part cue id -> its sounds, for the parts of what projects list
        self._clips = {}     # object id -> the game's clip it plays (_clip_of)
        self._segments = {}  # source -> the music segments that play it (_segments_of)
        self.stage, self.load_error = "starting", None
        self.game_where = {"path": None, "how": None}  # the data folder in use (or tried) and how it was found
        self.project: Project | None = None
        # what the Audio tab edits (options.py): one option of one group ({group id: option id}), or the base mod
        # ({}); target: where changes to slots no group has go, that group or options.BASE; _view is the project with
        # the pick, made again after every change (_shown)
        self.picks: dict[str, str] = {}
        self.target: str | None = ""
        self._view: Project | None = None
        self.undo_stack, self.redo_stack = [], []  # (label, the project before or after it, when it was made in ms)
        self.opened_at = _now_ms()  # when the project open now was opened (the History list)
        # {mod id: the version its last build moved it on to}: undo and redo never take a project below it, so the
        # next build never overwrites a ZIP already made (see _bump_version). By id, not path: another project made
        # later at the same path is another mod.
        self.version_floor: dict[str, int] = {}
        self.built_for: dict[str, str] = {}  # the same for the game version a build was made on (Project.built_for)
        self.built_from: dict[str, str] = {}  # and for what it was made from (Project.built_from)
        self.revision = 0  # counts the changes to what is open (edits, undo, redo, another project): project_state
        # Autosave (set_autosave): 0 writes the project file with every edit. Otherwise edits wait in memory until
        # the app saves them (its timer, Ctrl+S) or something needs the file (flush); unsaved_since is when the
        # oldest change the file doesn't have was made
        self.autosave_s = 0
        self.unsaved_since: float | None = None
        self._autosaver: threading.Thread | None = None
        self.jobs: dict[str, Job] = {}
        self.build_lock = threading.Lock()  # a build's "already running" check and its start, as one step
        self.notes_lock = threading.Lock()  # a change to the global notes file: read, change, write as one step
        self._facts = {}  # what project_state found out about the project's folder (_folder_facts)
        self._icons = {}  # the last icons drawn (icon), by project, frame and image file
        # Combine: each patch read (combine.Part) by its digest, and the digest of a patch by where it is and its time
        self._combine_parts, self._combine_ids = collections.OrderedDict(), {}
        self._content = None  # patchcontent.Content: the mod Tools ▸ Patch Content read last (content_scan)
        self._music_objs = None  # (index, the game's music objects): read when the Soundtrack first needs them
        self._started_with = None  # the game folder the command line named, kept when the game is read again
        self._game_checked = 0.0  # when _game_updated last looked at the game files
        self._update_failed = False  # reading the game again after an update failed: Steam was still writing
        self._reach = (None, {})  # (the project's settings, what they reach): _setting_reach, read again on a change
        self.game_language = None  # the language the game is set to in Steam ("brazilian"), once the game is found
        self.names_language = None  # the language the Index and the cue views are named in (the catalog, the library)
        if load:
            threading.Thread(target=self._load_game, daemon=True).start()
            threading.Thread(target=self._read_hd1, daemon=True).start()

    RENAMING = N_("Naming the sounds and the music in the new language")

    def set_language(self, language):
        """The window's language ("pt-BR"): what the core says from now on, and at the next start. With the game read,
        another language than the names are in makes them again (_rename) in the background: until that is done the
        stage is a step of loading, so the window waits, as at start-up, and asks for the Index again. The same
        language again changes nothing."""
        with self.lock:
            # the stage first: the window asks for the Index right after this
            rename = self.stage == "ready" and i18n.resolve(language) != self.names_language
            if rename:
                self.stage = self.RENAMING
            i18n.set_language(language)
        save_settings(language=language)
        if rename:
            threading.Thread(target=self._rename, daemon=True).start()
        return {"language": i18n.language()}

    def _rename(self):
        """Names everything again in the language in use: a new catalog and library on the same cue map, and the
        caches made from the old ones dropped (the Music view, Combine's readings). Again if the language changes
        meanwhile. If it fails, the names stay as they were."""
        from .catalog import Catalog
        from .library import Library
        while True:
            lang = i18n.language()
            try:
                cat = Catalog(self.catalog.cm)
                cat.entries
                lib = Library(cat)
                lib.archives
            except Exception:
                log.exception("naming in %s failed", lang)
                with self.lock:
                    self.stage = "ready"
                return
            with self.lock:
                if i18n.language() != lang:
                    continue
                self.catalog, self.lib, self.names_language = cat, lib, lang
                self.__dict__.pop("_music_json", None)
                self._combine_parts.clear()
                self._combine_ids.clear()
                self.stage = "ready"
                return

    # --- game data
    def _load_game(self, chosen=None, updated=False):
        """Reads the game: from `chosen` (a folder the command line names), else as Settings has it. updated: again,
        after Steam changed the game files (_game_updated)."""
        started = time.perf_counter()
        self._started_with = chosen
        try:
            from .catalog import Catalog
            from .cuemap import CueMap
            from .game import Game, locate, steam_language
            from .library import Library
            try:
                from .render import clean_spool
            except ImportError:
                pass  # no renderer (Audiodiver Utils has no numpy), so no spool files either
            else:
                clean_spool()
            threading.Thread(target=clean_temp, daemon=True, name="clean temp").start()  # beside the read, not before it
            folder, how = locate(chosen or load_settings().get("game_data"))
            again = bool(self.game_where.get("path"))  # another folder was chosen: this isn't the start-up read
            self.game_where = {"path": str(folder), "how": how}
            self.game_language = steam_language(folder)
            # the stages are translated as status() sends them: the window may set the language after this
            self.stage = (N_("The game updated. Reading the game audio again (about a minute)") if updated
                          else N_("Reading the game audio from the new folder") if again
                          else N_("Reading the game audio (the first run after a game update takes about a minute)"))
            ix = AudioIndex(Game(folder), log=lambda *a: None)
            self.stage = N_("Mapping the music")
            cm = CueMap(ix, log=lambda *a: None)
            while True:  # named in the language in use at the end (set_language may change it meanwhile)
                lang = i18n.language()
                cat = Catalog(cm)
                cat.entries  # name everything now, not on the first request
                self.stage = N_("Sorting the sounds")
                lib = Library(cat)
                lib.archives
                with self.lock:
                    if i18n.language() == lang:
                        self.ix, self.catalog, self.lib, self.names_language = ix, cat, lib, lang
                        self.stage = "ready"
                        break
            log.info("game data from %s (%s), ready in %.1f s", folder, how, time.perf_counter() - started)
            threading.Thread(target=self._warm, daemon=True, name="warm music").start()
        except Exception as e:
            self.load_error, self.stage = str(e) if isinstance(e, FileNotFoundError) else f"{type(e).__name__}: {e}", "failed"
            if updated:  # Steam may still be writing: status() tries again a little later
                self.load_error = tr("The game files are still changing. Audiodiver reads them again when Steam is done.")
                self._game_checked = time.time()
            log.exception("loading the game failed")
        self._update_failed = updated and self.stage == "failed"

    def _warm(self):
        """The game's music objects, read once the game is: the first music opened waited 1.2 s for them."""
        try:
            self._music()
        except Exception:  # noqa: BLE001 - the first music opened reads them, and says what went wrong
            log.exception("reading the music ahead failed")

    def _read_hd1(self):
        """Helldivers 1 at start-up, beside Helldivers 2: the Library gains it when this is done."""
        try:
            self._load_hd1()
        finally:
            self.hd1_loading = False
            self._hd1_done.set()

    def _await_hd1(self):
        """Waits for Helldivers 1 while it is being read after start-up (a project of that game, opened or new)."""
        self._hd1_done.wait(timeout=180)

    def set_game_folder(self, path=None):
        """Reads the game from another folder (None: find it through Steam again) and saves that choice. The folder
        is checked first, so a wrong one changes nothing; then the game data loads again, as at start-up."""
        from .game import data_folder
        if self.stage not in ("ready", "failed"):
            raise EditorError(tr("The game is still loading. Try again when it's done."))
        if any(j.state == "running" for j in self.jobs.values()):
            raise EditorError(tr("Wait for the build or export to finish first"))
        chosen = None
        if path:
            try:
                chosen = str(data_folder(path))
            except ValueError as e:
                raise EditorError(str(e)) from None
        save_settings(game_data=chosen)
        self._read_game_again({"path": chosen, "how": "chosen" if chosen else None})
        return self.status()

    def _read_game_again(self, where: dict, updated=False):
        """Drops what was read of the game and reads it again, as at start-up."""
        with self.lock:
            self.ix, self.catalog, self.lib, self.load_error, self.texts = None, None, None, None, None
            self._cue_sets, self._clips, self._segments, self.names_language = {}, {}, {}, None
            self._music_objs = None
            self.__dict__.pop("_music_json", None)
            self.stage = "starting"
            self.game_where = where
        threading.Thread(target=self._load_game, kwargs={"chosen": self._started_with, "updated": updated},
                         daemon=True).start()

    GAME_CHECK_S = 5  # how often, at most, the core looks whether Steam changed the game files

    def _game_updated(self, now=False) -> bool:
        """Whether Steam changed the game files since they were read (an update while the core runs). If so, and no
        job is running, the game is read again; meanwhile the window shows the loading, as at start-up."""
        if not now and time.time() - self._game_checked < self.GAME_CHECK_S:
            return False
        if self.stage == "failed" and self._update_failed and time.time() - self._game_checked >= 6 * self.GAME_CHECK_S:
            self._game_checked = time.time()
            self._read_game_again(dict(self.game_where), updated=True)
            return True
        if self.stage != "ready" or not self.ix:
            return False
        self._game_checked = time.time()
        changed = getattr(getattr(self.ix, "game", None), "changed", None)
        if not callable(changed) or not changed():
            return False
        if not any(j.state == "running" for j in self.jobs.values()):
            log.info("the game files changed (a game update): reading them again")
            self._read_game_again(dict(self.game_where), updated=True)
        return True

    def wait_ready(self, timeout=600):
        t0 = time.time()
        while self.stage not in ("ready", "failed") and time.time() - t0 < timeout:
            time.sleep(0.1)
        if self.stage != "ready":
            raise EditorError(self.load_error or "game data not loaded")

    UPDATED = N_("The game updated while Audiodiver was open. Audiodiver is reading it again: try again when that is done.")
    UNREADABLE = N_("A game file can't be read. In Steam, verify the integrity of the game files, then try again.")

    def require_game(self, game=None):
        """Refuses while the game something needs isn't read: `game` ("hd1", "hd2"), else the open project's, else
        Helldivers 2. Each game is read on its own, so a Helldivers 1 project works without Helldivers 2."""
        if (game or (self.project.game if self.project else "hd2")) == "hd1":
            if self.hd1:
                return
            raise EditorError(tr("Helldivers 1 is still being read. Try again in a moment.") if self.hd1_loading else
                              tr("Helldivers 1 wasn't found. Choose the game folder in Settings ▸ System."))
        if self._game_updated():
            raise EditorError(tr(self.UPDATED))
        if self.stage != "ready":
            # a step of the loading is a message (translated as status() sends it); "starting" is a state
            stage = self.stage if self.stage in ("starting", "ready", "failed") else tr(self.stage)
            raise EditorError(self.load_error or tr("still loading: {stage}").format(stage=stage))

    def status(self):
        from . import __version__, akd
        self._game_updated()
        game = None
        if self.ix:
            game = {"data": str(self.ix.game.data), "banks": len(self.ix.banks),
                    "music_banks": len(self.ix.music_banks)}
        # "starting", "ready" and "failed" are states the window reads; the others are steps it shows
        stage = self.stage if self.stage in ("starting", "ready", "failed") else tr(self.stage)
        return {"version": __version__, "stage": stage, "error": self.load_error, "game": game,
                "game_folder": {**self.game_where, "chosen": load_settings().get("game_data")},
                "hd1_folder": {**self.hd1_where, "chosen": load_settings().get("hd1_contents")}, "hd1": bool(self.hd1),
                "hd1_loading": self.hd1_loading,
                # each game on its own (the window opens on Home before either is read): "scanning", "ready" or
                # "missing", and what is being done or what went wrong
                "games": {"hd2": {"state": "ready" if stage == "ready" else "missing" if stage == "failed" else "scanning",
                                  "detail": self.load_error if stage == "failed" else "" if stage == "ready"
                                  else "" if stage == "starting" else stage},
                          "hd1": {"state": "ready" if self.hd1 else "scanning" if self.hd1_loading else "missing",
                                  "detail": ""}},
                # for Automatic in Settings ▸ System ▸ Language: the game's language in Steam, then Windows'
                "languages": {"game": self.game_language, "system": i18n.system_language(),
                              "core": i18n.language()},
                "log": str(LOG_FILE),
                "loudness_missing": akd.unavailable(),
                "jobs": [j.to_json() for j in self.jobs.values() if j.state == "running"],  # a reloaded window follows them
                "project": self.project_state() if self.project else None}

    def cues(self):
        """Every music cue with something to replace in it, named, in the game's own structure (catalog.py)."""
        self.require_game()
        return self.catalog.entries

    def music(self):
        """The game's music by where a player hears it (musiclist.py): the Index's first category."""
        self.require_game()
        if not hasattr(self, "_music_json"):
            self._music_json = self.catalog.music.to_json()
        return self._music_json

    def _load_hd1(self):
        """Helldivers 1 for the Library. Without it, or if it can't be read, the Library has Helldivers 2 alone."""
        from . import hd1
        with self._hd1_lock:  # the read after start-up, and one for a folder chosen in Settings
            self.hd1 = None
            contents, how = hd1.locate(load_settings().get("hd1_contents"))
            self.hd1_where = {"path": str(contents) if contents else None, "how": how}
            try:
                if contents:
                    started = time.perf_counter()
                    read = hd1.Hd1.read(contents)
                    read.same_everywhere()  # once per game version, here rather than when the Library first opens
                    self.hd1 = read
                    log.info("Helldivers 1 from %s: %d clips, read in %.1f s", contents, len(self.hd1.where),
                             time.perf_counter() - started)
            except Exception:
                log.exception("reading Helldivers 1 failed")

    def set_hd1_folder(self, path=None):
        """Reads Helldivers 1 from another folder (None: find it through Steam again) and saves that choice. The folder
        is checked first, so a wrong one changes nothing. Helldivers 2 stays as it is."""
        from . import hd1
        self._await_hd1()  # the start-up read first: it would put back what it found
        if any(j.state == "running" for j in self.jobs.values()):
            raise EditorError(tr("Wait for the build or export to finish first"))
        chosen = None
        if path:
            try:
                chosen = str(hd1.contents_folder(path))
            except ValueError as e:
                raise EditorError(str(e)) from None
        save_settings(hd1_contents=chosen)
        self._load_hd1()
        if chosen and not self.hd1:
            raise EditorError(tr("Helldivers 1 couldn't be read from {folder}").format(folder=chosen))
        return self.status()

    def index(self):
        """The Library's Index: the music and the sound sets the community has named, by category (library.py), then
        Helldivers 1 (hd1.py). Either game alone while the other is still being read or wasn't found."""
        got = self._library_of_hd2(lambda: self.lib.index(), {"categories": []})
        return {**got, "categories": [*got["categories"], *self.hd1.categories(i18n.language())]} if self.hd1 else got

    def _library_of_hd2(self, read, empty):
        """What the Library has of Helldivers 2, or `empty` while only Helldivers 1 is read (which stays as it was)."""
        if self.hd1 and (self.stage != "ready" or not self.lib):
            return empty
        self.require_game("hd2")
        return read()

    def archives(self):
        """The Library's All Archives: every archive with audio in it, named and tagged where the Index knows it, then
        the banks of Helldivers 1."""
        got = self._library_of_hd2(lambda: self.lib.archives, [])
        return [*got, *self.hd1.archives(i18n.language())] if self.hd1 else got

    def item(self, item_id):
        """An Index item or an archive ("archive:<name>") as something to open: its parts are cues to ask `cue`
        for."""
        self.require_game()
        try:
            if str(item_id).startswith("hd1:") and self.hd1:
                self.hd1.categories(i18n.language())
                return self.hd1.item(str(item_id))
            return self.lib.item(str(item_id))
        except KeyError:
            raise EditorError(tr("{item} is not in this game version").format(item=item_id)) from None

    def cue(self, cue_id, mine=False, ids=False):
        """What opens in the middle: a music cue by its id, a bank's sounds as "bank:<id>", an archive's loose
        streams as "streams:<archive>", or one sound as "sfx:<source>". mine: a bank's sounds with the audio the open
        project adds to them (the Audio tab's view; the Library shows the game's). ids: a bank's sounds by container
        id, as the bank's tree (Settings, Sound names)."""
        self.require_game()
        try:
            cue_id = str(cue_id)
            if cue_id.startswith("hd1:") and self.hd1:
                self.hd1.categories(i18n.language())
                return self.hd1.view(cue_id)
            view = self.catalog.cue(int(cue_id)) if cue_id.isdigit() else \
                self.lib.view(cue_id, self._overlay() if mine else None, ids is True)
        except KeyError:
            raise EditorError(tr("No cue {id}").format(id=cue_id)) from None
        # a playlist says whether it plays its slots top to bottom (the Soundtrack shows the order when it doesn't)
        if cue_id.isdigit() and view.get("kind") == "playlist":
            from . import music, soundtrack as st
            pl = self._music().get(int(cue_id))
            if isinstance(pl, music.MusicPlaylist):
                view["ordered"] = st.in_order(pl.root, st.entry_item(self._music(), pl.id))
        # every slot also says the file id of the stream that holds its audio ("" when it is only inside banks): the
        # 64-bit id modders often go by. In the Audio tab, a slot that an imported mod's settings reach lists them
        # (`mod_settings`, _setting_reach): the details panel shows them, as builds include them
        p = self.project
        reach = self._setting_reach(p) if mine and p and p.settings else {}
        for seg in view.get("segments_detail", []):
            for st in seg["stems"]:
                for sl in st["slots"]:
                    if "stream" not in sl:
                        fid = self.ix.stream_file(int(sl["source"]))
                        sl["stream"] = str(fid) if fid is not None else ""
                    if reach and (got := reach.get(int(sl.get("was") or sl["source"]))):
                        sl["mod_settings"] = got
                    self._slot_curve(sl, st, p if mine else None)
        return view

    def _slot_curve(self, sl: dict, st: dict, p: Project | None):
        """The curve a slot draws: the track's that this view lists it on, else the first that has one; on a project's
        slot, a mod's in place of the game's (and said under Imported Settings)."""
        from . import music
        sid, track = int(sl["source"]), int(st["track"]) if str(st.get("track", "")).isdigit() else 0
        if got := self.catalog.cm.curves.get(sid):
            sl["curve"] = got.get(track) or next(iter(got.values()))
        if p and track in p.curves and (mod := music.level_view([music.ClipCurve(*c) for c in p.curves[track]], sid)):
            sl["curve"] = mod
            sl["mod_settings"] = [*sl.get("mod_settings", ()), {"object": str(track), "kind": "track", "settings": [
                {"name": tr("Volume curve"), "value": 0, "unit": "", "text": tr("From the mod")}]}]

    def _setting_reach(self, p: Project) -> dict[int, list[dict]]:
        """{the game's clip: [{object, kind, settings}]}: the settings an imported mod made (Project.settings) on the
        Sounds and MusicTracks that play each clip and on the containers above them. kind: "sound", "track" or
        "container"; settings: [{name, value, unit}] (combine.prop_name, prop_unit). Each object is read in the first
        bank that has it. Kept until the settings change."""
        from . import bank as wbank, combine as cb
        from .addition import CONTAINERS, parent_of
        from .bank import MUSIC_TRACK, SOUND
        key = repr(sorted(p.settings.items()))
        if self._reach[0] == key:
            return self._reach[1]
        out, trees = collections.defaultdict(list), {}

        def tree(bid):  # a bank's objects, and the children of each Sound's and container's parent
            if bid not in trees:
                hirc = wbank.parse(self.ix.bank_files(bid)[0])[1]
                kids = collections.defaultdict(list)
                for o, (t, body) in hirc.items():
                    if t in (SOUND, *CONTAINERS):
                        try:
                            kids[parent_of(t, body)].append(o)
                        except (IndexError, struct.error):
                            pass
                trees[bid] = (hirc, kids)
            return trees[bid]
        for o, sset in p.settings.items():
            shown = [{"name": cb.prop_name(k), "value": round(v, 2), "unit": cb.prop_unit(k)}
                     for k, v in sorted(sset.items()) if v is not None]
            if not shown or not (copies := self.ix.copies(o)):
                continue
            try:
                hirc, kids = tree(copies[0])
            except (KeyError, ValueError, struct.error):
                continue
            if o not in hirc:
                continue
            t, body = hirc[o]
            entry = {"object": str(o), "kind": "sound" if t == SOUND else "track" if t == MUSIC_TRACK else "container",
                     "settings": shown}
            clips, todo, seen = set(), [o], set()
            while todo:  # the object, and everything under a container
                x = todo.pop()
                if x in seen or x not in hirc:
                    continue
                seen.add(x)
                tt, b = hirc[x]
                if tt in (SOUND, MUSIC_TRACK):
                    clips.update(wbank.source_ids(tt, b))
                else:
                    todo += kids.get(x, [])
            for c in clips:
                out[c].append(entry)
        self._reach = (key, dict(out))
        return self._reach[1]

    def find(self, query: str):
        """Where an id leads: [{cue, source, item}] for a source id, a stream's file id, a cue id or a bank id."""
        self.require_game()
        try:
            n = int(str(query).strip())
            return [*self.lib.places(n), *(self.hd1.places(n) if self.hd1 else ())]
        except (ValueError, OverflowError):
            return []

    def find_text(self, query: str, limit: int = 200):
        """Where a name leads: [{cue, source, item, archives, label}] for the slots and cues whose community label or
        clip note has every word of the query, after the items and slots whose global note has them (`note`: true,
        the note's first line as the label; an item's has no cue). Places outside the Index (no item) are left out,
        and so are the banks that hold a clip of music: its cues are where it is replaced."""
        self.require_game()
        words = str(query).lower().split()
        if sum(map(len, words)) < 3:
            return []
        from . import notes
        from .catalog import label_shown
        has = lambda text: all(w in text.lower() for w in words)
        cat, out, seen = self.catalog, [], set()
        try:
            mine = self._read_global()
        except EditorError:  # Settings ▸ System says what is wrong with the file
            mine = {}
        for key, text in mine.items():
            kind, _, rest = key.partition(":")
            if not has(text):
                continue
            label = notes.first_line(text)
            if kind == "item" and (rest, None, None) not in seen:
                seen.add((rest, None, None))
                out.append({"cue": None, "source": None, "item": rest, "archives": [], "label": label, "note": True})
            elif kind == "clip" and rest.isdigit():
                places = [p for p in self.lib.places(int(rest)) if p["item"]]
                for p in [p for p in places if p["cue"].isdigit()] or places:
                    if (at := (p["item"], p["cue"], p["source"])) not in seen:
                        seen.add(at)
                        out.append({**p, "label": label, "note": True})
            if len(out) >= limit:
                return out
        named = [*cat.labels.items(), *((k, [c["label"]]) for k, c in cat.clips.items() if c.get("label"))]
        for key, labels in named:
            # one label has every word, in English (players know the sounds by it) or in the language in use: it
            # says why it matched, in the language in use
            label = None
            for l in labels:
                shown = label_shown(l)
                if has(l) or has(shown):
                    label = shown
                    break
            if label is None:
                continue
            places = [p for p in self.lib.places(int(key)) if p["item"]]
            for p in [p for p in places if p["cue"].isdigit()] or places:
                at = (p["item"], p["cue"], p["source"])
                if at in seen:
                    continue
                seen.add(at)
                out.append({**p, "label": label})
                if len(out) >= limit:
                    return out
        return out

    # --- vanilla and project audio for preview
    def vanilla_wav(self, sid: int) -> Path:
        """The vanilla audio of a source decoded to WAV (cached). A clip of its own's is the clip it stands in for."""
        from .audio import cache_lock
        self.require_game()
        if self.hd1 and self.hd1.has(sid):
            return self.hd1.wav(sid)
        if sid in self._added():
            if (was := self._original(sid)) is None:
                raise EditorError(tr("A new take has no original audio"))
            sid = was
        out = CACHE_DIR / "preview" / f"{sid}.wav"
        with cache_lock(out):
            if not out.exists():
                out.parent.mkdir(parents=True, exist_ok=True)
                src = CACHE_DIR / "preview" / f"{sid}.wem"
                try:
                    data = self.ix.wem(sid)
                except KeyError:  # a "No audio" slot: the game's data names it, no file holds it
                    raise EditorError(tr("Sound {id} has no audio in the game files").format(id=sid)) from None
                src.write_bytes(data)
                tmp = out.with_name(f"{sid}.partial.wav")
                subprocess.run([wem.VGMSTREAM, "-o", str(tmp), str(src)], check=True, capture_output=True)
                tmp.replace(out)
                src.unlink()
        return out

    def project_audio(self, sid: int) -> Path:
        self._need_project()
        r = self._rep(sid)
        path = self.project.audio_path(r)
        if not path.exists():
            raise EditorError(tr("{path} wasn't found").format(path=path))
        try:
            return self.project.heard_path(r)
        except (subprocess.CalledProcessError, ValueError, OSError):
            raise EditorError(tr("Can't read the audio in {file}").format(file=path.name)) from None

    def peaks(self, kind, source=None, path=None, buckets=1200, full=255):
        """Waveform peaks of the game's audio ("vanilla"), the assigned audio ("project") or any file ("file"), on a
        scale of 0 to `full`: 255, or 32767 for a waveform zoomed in on a quiet sound."""
        from . import audio
        try:
            buckets = int(buckets)
        except (TypeError, ValueError, OverflowError):
            raise EditorError("The waveform's width is a whole number") from None
        buckets = max(1, min(120_000, buckets))
        if full not in (255, 32767):
            raise EditorError("Peaks go up to 255 or 32767")
        if kind == "vanilla":
            f = self.vanilla_wav(self._source(source, either=True))  # the Library of either game
        elif kind == "project":
            f = self.project_audio(self._source(source))
        elif kind == "file":
            if not given(path):
                raise EditorError(tr("Choose an audio file"))
            f = Path(path)
            if not f.is_file():
                raise EditorError(tr("{path} wasn't found").format(path=f))
        else:
            raise EditorError(f"Unknown waveform kind {kind}")
        try:
            return audio.peaks(f, buckets, full)
        except (subprocess.CalledProcessError, ValueError, OSError):
            raise EditorError(tr("Can't read the audio in {file}").format(file=f.name)) from None

    def _slice_dir(self, audio_path) -> Path:
        from .audio import slice_folder
        return slice_folder(self.project.path.parent, Path(audio_path))

    def slice_info(self, audio_path):
        """Peaks of a song to slice, fine enough to zoom in on (one per 2.5 ms, at most 120,000), plus the cut points
        used the last time it was sliced in this project."""
        from . import audio
        self._need_project()
        if not given(audio_path):
            raise EditorError(tr("Choose a song to slice"))
        ms = audio.duration_ms(Path(audio_path)) or 0
        buckets = int(min(120_000, max(2000, ms / 2.5)))
        home, song = self.project.path.parent, Path(audio_path)
        # then where cuts were kept before: the slices folder beside the project file, by song, and before songs had
        # a folder each
        places = [self._slice_dir(audio_path), audio.slice_folder(home, song, legacy=True), home / "slices" / song.stem]
        return {**self.peaks("file", path=audio_path, buckets=buckets, full=32767),  # 16-bit: quiet songs zoom in
                "previous": next(filter(None, (audio.previous_cuts(d, song) for d in places)), None)}

    def slice_fill(self, cue_id, audio_path, bounds_ms, start_source=None, sources=None):
        """Cuts one song at bounds_ms and assigns the pieces, in order: to `sources` when given (the slice tool's
        one slot per segment, so layers that play together don't get consecutive pieces), else to the cue's slots
        from start_source on."""
        from . import audio
        self.require_game()
        self._need_project()
        self._relative(self.project, audio_path)  # same checks as any assigned file
        if not isinstance(bounds_ms, list):
            raise EditorError("The cut points are a list of milliseconds")
        try:
            pieces = audio.slice_song(Path(audio_path), bounds_ms, self._slice_dir(audio_path))
        except ValueError as e:
            raise EditorError(str(e)) from None
        except OSError as e:
            raise EditorError(os_error(e)) from None
        if sources:
            return self._slice_into(cue_id, sources, [str(p) for p in pieces])
        return self.fill(cue_id, [str(p) for p in pieces], start_source=start_source)

    def _slice_into(self, cue_id, sources, files):
        """The slice tool's pieces into `sources`, in order, as one undo step (fill_sources). In a segment of several
        layers (Catalog._layered for the Extraction music, Catalog._by_layer for the others), a piece goes into its
        layer in every state, so the song plays at low and high intensity alike, and the other layers that have no
        new audio yet are muted (their timing kept), so it plays alone. A slot the game never plays is left out."""
        from .audio import natural
        self.require_game()
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the files and the slots to fill"))
        files = sorted((str(f) for f in files), key=natural)
        targets = list(dict.fromkeys(self._source(s) for s in sources))
        layers = {}  # source -> (its layer's other sources, the other layers' sources)
        try:
            detail = self.catalog.cue(int(cue_id))["segments_detail"]
        except (KeyError, ValueError, EditorError):
            detail = []
        for seg in detail:
            slots = [sl for st in seg["stems"] for sl in st["slots"]
                     if "layer" in sl and not sl["locked"] and not sl.get("absent") and not sl.get("unused")]
            for sl in slots:
                layers[int(sl["source"])] = ([int(o["source"]) for o in slots if o["layer"] == sl["layer"] and o is not sl],
                                             [int(o["source"]) for o in slots if o["layer"] != sl["layer"]])

        def apply(p):
            for sid, f in zip(targets, files):
                self._set(p, sid, f)
                same, others = layers.get(sid, ((), ()))
                for o in same:
                    self._set(p, o, f)
                    self._replacement(p, o).fit_timing = self._replacement(p, sid).fit_timing
                for o in others:
                    if not self._replacement(p, o):
                        p.replacements.append(Replacement(target=o, audio="", silence=True, fit_timing=False))
        return self._edit("fill", apply)

    # --- project lifecycle
    @staticmethod
    def _project_path(path, folder: bool) -> Path:
        """Where a new project chosen at path (a full path) goes: the .audi file, with a folder of its own there when
        folder is set, named like the file, unless the folder chosen is named like it already."""
        from .projectfiles import folder_name
        path = Path(path).resolve()
        if path.suffix.lower() != ".audi":
            path = path.with_name(path.name + ".audi")  # "Dune 2.0" is Dune 2.0.audi, not Dune 2.audi
        if folder and path.parent.name.casefold() != path.stem.casefold():
            path = path.parent / folder_name(path.stem) / path.name
        return path

    def new_project(self, path, name, folder=False, tabs=None, game="hd2"):
        """A new, empty project at path. folder: the project gets a folder of its own there, named like the file
        (`Dune.audi` chosen in Mods is Mods/Dune/Dune.audi), unless the folder chosen is named like it already.
        tabs: the hideable tabs it shows (project.TABS), as Settings has them; None leaves it to Settings. game: the
        game it makes a mod for (project.GAMES)."""
        from .project import GAMES
        if not given(path) or not Path(path).is_absolute():
            raise EditorError(tr("Choose where to save the project (a full path)"))
        if tabs is not None and (tabs := tab_list(tabs)) is None:
            raise EditorError("The tabs are some of " + ", ".join(TABS))
        if game not in GAMES:
            raise EditorError("The game is one of " + ", ".join(GAMES))
        if game == "hd1":
            self._await_hd1()
        if game == "hd1" and not self.hd1:
            raise EditorError(tr("Helldivers 1 wasn't found. Choose the game folder in Settings ▸ System."))
        path = self._project_path(path, folder)
        if path.exists():
            raise EditorError(tr("{file} already exists in {folder}").format(file=path.name, folder=path.parent))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise EditorError(tr("Can't make the folder {folder}: {why}").format(folder=path.parent,
                                                                                why=os_error(e))) from None
        name = str(name or "").strip() or path.stem.strip() or "My mod"  # English: mod managers take ASCII names only
        with self.lock:
            self.flush()  # the project open until now keeps what waits
            self.project = Project(name=name, path=path, library=[], tabs=tabs, game=game)  # blank: nothing to edit yet
            self._picks_off()
            self.project.save()
            self.undo_stack, self.redo_stack, self.opened_at = [], [], _now_ms()
            self.revision += 1
        if folder:  # the next new project is offered the same place
            save_settings(projects_folder=str(path.parent.parent))
        return self.project_state()

    def open_project(self, path):
        if not given(path) or not Path(path).is_absolute():
            raise EditorError(tr("Choose a .audi project file (a full path)"))
        path = Path(path).resolve()
        if self.project and self.project.path == path:
            return self.project_state()  # already open: keep its undo history
        if path.is_dir():
            raise EditorError(tr("{name} is a folder. Choose a .audi project file.").format(name=path.name))
        if not path.exists():
            raise EditorError(tr("{path} wasn't found").format(path=path))
        try:
            p = Project.load(path)
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=path.name, why=os_error(e))) from None
        except ProjectFormatError as e:
            raise EditorError(e.about(path.name)) from None
        except (ValueError, KeyError, TypeError):  # not JSON at all: cut short, or another kind of file
            raise EditorError((tr("{file} is damaged (it can't be read)") if path.suffix.lower() == ".audi"
                               else tr("{file} isn't an Audiodiver project")).format(file=path.name)) from None
        if p.game == "hd1":
            self._await_hd1()
        if p.game == "hd1" and not self.hd1:
            raise EditorError(tr("{file} makes a mod for Helldivers 1, which wasn't found. Choose the Helldivers 1 folder in "
                                 "Settings ▸ System.").format(file=path.name))
        if p.game != "hd1" and self.stage == "failed":
            raise EditorError(tr("{file} makes a mod for Helldivers 2, which wasn't found. Choose the game folder in "
                                 "Settings ▸ System.").format(file=path.name))
        with self.lock:
            self.flush()
            self.project, self.undo_stack, self.redo_stack, self.opened_at = p, [], [], _now_ms()
            self._picks_off()
            self.revision += 1
        return self.project_state()

    def save_project(self):
        """Writes the project file now (Ctrl+S, and the app's autosave timer). With autosave at once every edit saves
        it already; then this is for a file that was changed on disk meanwhile."""
        with self.lock:
            try:
                self._need_project().save()
            except OSError as e:
                raise EditorError(_unsaved(e, self.project.path)) from None
            self.unsaved_since = None
            return self.project_state()

    def set_autosave(self, minutes=0):
        """How often edits go into the project file: 0 with each edit, else every 1 to AUTOSAVE_MAX minutes. The
        app's timer saves (save_project); a thread here saves a minute after that if the app hasn't (a window that
        sleeps). Going back to 0 saves what waits."""
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= AUTOSAVE_MAX:
            raise EditorError(f"Autosave is 0 (with each change) to {AUTOSAVE_MAX} minutes")
        with self.lock:
            self.autosave_s = minutes * 60
            if not minutes:
                self.flush()
            elif not self._autosaver:
                self._autosaver = threading.Thread(target=self._autosave_loop, daemon=True, name="autosave")
                self._autosaver.start()
        return {"minutes": minutes}

    def _autosave_loop(self):
        while True:
            time.sleep(5)
            with self.lock:
                due = (self.autosave_s and self.unsaved_since is not None
                       and time.monotonic() - self.unsaved_since >= self.autosave_s + 60)
            if due:
                try:
                    self.flush()
                except EditorError as e:
                    log.warning("autosave: %s", e)

    def _store(self, p: Project):
        """An edited project: written now (autosave with each change), or left waiting for the next save."""
        if self.autosave_s:
            if self.unsaved_since is None:
                self.unsaved_since = time.monotonic()
        else:
            p.save()
            self.unsaved_since = None

    def flush(self):
        """Writes the open project's waiting changes, before anything that reads the project file or leaves the
        project (a build, a move, closing it, the app closing)."""
        with self.lock:
            if self.project and self.unsaved_since is not None:
                try:
                    self.project.save()
                except OSError as e:
                    raise EditorError(_unsaved(e, self.project.path)) from None
                self.unsaved_since = None

    def close_project(self):
        with self.lock:
            self.flush()
            self.project, self.undo_stack, self.redo_stack, self.opened_at = None, [], [], _now_ms()
            self._picks_off()
            self.revision += 1

    def _need_project(self):
        """The open project: Main, with its options. Saving, building and every setting of the project go by this;
        what the Audio tab shows and edits while a choice is picked is _shown."""
        if not self.project:
            raise EditorError(tr("No project open"))
        return self.project

    def _shown(self) -> Project:
        """The project as the Audio tab shows it: the base mod, or with the options its pickers pick
        (options.resolve; a view, never saved)."""
        p = self._need_project()
        if self.picks:
            self._retarget(p)  # an undo can take a picked group away
        if not self.picks:
            return p
        if self._view is None:
            self._view = self._resolve(self.picks)
        return self._view

    def _resolve(self, picks: dict, p: Project | None = None) -> Project:
        """The project a set of picks ({group id: option id}) plays (options.resolve)."""
        from . import options
        return options.resolve(p or self._need_project(), picks, self._target)

    def _sources(self):
        """{source id: replacement} for the open project's targets that resolve in this game version (or are clips
        it adds), as the Audio tab shows them (with the choice the Editing switch picks)."""
        out, added = {}, self._added()
        for r in self._shown().replacements:
            try:
                out[r.target if r.target in added or not self.ix or self._hd1p() else self.ix.resolve(r.target)] = r
            except KeyError:
                pass
        return out

    # --- audio the project adds (addition.py): new takes, layers, clips of their own
    def _added(self) -> dict:
        """{new clip: its addition} of the open project."""
        return self.project.added() if self.project else {}

    def _overlay(self):
        """The open project's added audio, as the banks' views show it (library.Added)."""
        from .library import Added
        p = self.project
        if not p or not p.additions:
            return None
        return Added(takes=tuple((a.container, a.sound, a.source) for a in p.additions if a.kind == "take"),
                     layers=tuple((a.container, a.beside) for a in p.additions if a.kind == "layer"),
                     own=tuple((a.sound, a.source) for a in p.additions if a.kind == "own"))

    def _clip_of(self, oid: int) -> int | None:
        """The game's clip a Sound plays, or the first take of a container plays (kept: it reads a bank)."""
        from .addition import first_clip
        if oid not in self._clips:
            self._clips[oid] = first_clip(self.ix, oid)
        return self._clips[oid]

    def _stand_ins(self, p: Project) -> dict:
        """{the game's clip: [{"place", "banks"}]}, one entry per Sound that plays a clip of its own in place of
        it: the Audio tab tags the other Sounds that play the clip, which keep the Original. place: the Library's
        name of the Sound's first bank."""
        out = {}
        if not self.ix or not self.lib:
            return out
        for a in p.additions:
            if a.kind == "own" and (clip := self._clip_of(a.sound)) is not None:
                banks = self.ix.copies(a.sound)
                out.setdefault(str(clip), []).append({"place": self.lib.bank_label(banks[0]) if banks else "",
                                                      "banks": [str(b) for b in banks]})
        return out

    def _original(self, sid: int) -> int | None:
        """The game's clip an added clip stands in for: a clip of its own's; None for a new take."""
        a = self._added().get(sid)
        return self._clip_of(a.sound) if a and a.kind == "own" else None

    def _anchor(self, sid: int) -> int:
        """The game's clip that says where an added clip is listed: the one it stands in for, or one of the sound's
        it is a take of (a layer's: of the sound it plays with). Any other clip is its own anchor."""
        a = self._added().get(sid)
        if not a or not self.ix:
            return sid
        if a.kind == "own":
            return self._clip_of(a.sound) or sid
        beside = {x.container: x.beside for x in self.project.additions if x.kind == "layer"}
        return self._clip_of(beside.get(a.container, a.container)) or sid

    @staticmethod
    def _tidy(p: Project):
        """Added audio is its audio: a take or a clip of its own whose new audio is gone goes too, and a layer
        without takes."""
        have = {r.target for r in p.replacements}
        kept = [a for a in p.additions if a.kind == "layer" or a.source in have]
        used = {a.container for a in kept if a.kind == "take"}
        p.additions = [a for a in kept if a.kind != "layer" or a.container in used]

    def _tidy_cues(self, p: Project):
        """Cue points are in ms of a segment's new audio: when the last of it goes, so do they (left behind, they
        would move the game's own cue points)."""
        if not p.segment_overrides or not self.catalog:
            return
        have = {self._target(r.target) for r in p.replacements}
        for seg in list(p.segment_overrides):
            cue = next((self.catalog.cm.cues[c] for c in self.catalog.cm.by_segment.get(seg, [])), None)
            if cue is None:
                continue  # a segment this game version doesn't have: kept, as the build leaves it out
            sources = {sl["source"] for s in cue["segments"] if s["segment"] == seg
                       for st in s["stems"] for sl in st["slots"]}
            if not sources & have:
                del p.segment_overrides[seg]

    def _new_ids(self, p: Project, n: int) -> list[int]:
        """n new ids the game and the project don't use."""
        from .addition import new_id
        taken, out = set(self.ix.taken) | p.made_ids() | {r.target for r in p.replacements}, []
        for _ in range(n):
            out.append(new_id(taken))
            taken.add(out[-1])
        return out

    def _audio_files(self, files) -> list[str]:
        from .audio import natural
        if not isinstance(files, list) or not files or not all(given(f) for f in files):
            raise EditorError(tr("Choose the audio files to add"))
        return sorted((str(f) for f in files), key=natural)

    def add_takes(self, container, files):
        """New takes in a random container (the game's, or a layer's), one per file, in file-name order, as one
        undo step: the container picks them like its other takes. The answer's `sources` are their slots."""
        from .addition import take_problem
        self._not_hd1()
        self.require_game()
        files = self._audio_files(files)
        cid, made = self._object_id(container), []
        p = self._need_project()
        if not any(a.kind == "layer" and a.container == cid for a in p.additions):
            if why := take_problem(self.ix, cid):
                raise EditorError(why)

        def apply(p):
            for f in files:
                sound, source = self._new_ids(p, 2)
                p.additions.append(Addition("take", container=cid, sound=sound, source=source))
                self._set(p, source, f)
                made.append(str(source))
        return {**self._edit("add take", apply), "sources": made}

    def add_layer(self, beside, files):
        """A layer beside one of the game's containers, with a take per file, as one undo step: it plays whenever
        that container plays. The answer's `sources` are the takes' slots."""
        from .addition import layer_problem
        self._not_hd1()
        self.require_game()
        files = self._audio_files(files)
        cid, made = self._object_id(beside), []
        self._need_project()
        if why := layer_problem(self.ix, cid):
            raise EditorError(why)

        def apply(p):
            (layer,) = self._new_ids(p, 1)
            p.additions.append(Addition("layer", container=layer, beside=cid))
            for f in files:
                sound, source = self._new_ids(p, 2)
                p.additions.append(Addition("take", container=layer, sound=sound, source=source))
                self._set(p, source, f)
                made.append(str(source))
        return {**self._edit("add layer", apply), "sources": made}

    def own_clip(self, source, sound):
        """Gives one Sound a clip of its own: the new audio in its slot plays only where that Sound plays, and the
        other Sounds that play the clip keep the original. The answer's `source` is the slot it moves to."""
        from .addition import sound_clip
        self._not_hd1()
        self.require_game()
        sid, snd, made = self._source(source), self._object_id(sound), []
        if sound_clip(self.ix, snd) != sid:
            raise EditorError(tr("Sound {sound} doesn't play {source}").format(sound=snd, source=sid))
        if any(a.kind == "own" and a.sound == snd for a in self._need_project().additions):
            raise EditorError(tr("That sound already has a separate clip"))

        def apply(p):
            r = self._replacement(p, sid)
            if not r:
                raise EditorError(tr("Add new audio to the slot first"))
            (new,) = self._new_ids(p, 1)
            p.additions.append(Addition("own", sound=snd, source=new))
            r.target = new
            made.append(str(new))
        return {**self._edit("own clip", apply), "source": made[0]}

    def shared_clip(self, source):
        """Takes a clip of its own back: the new audio goes to every Sound that plays the clip again. The answer's
        `source` is the slot it moves to."""
        self.require_game()
        sid = self._source(source)
        a = self._added().get(sid)
        if not a or a.kind != "own":
            raise EditorError(tr("That slot doesn't have a separate clip"))
        was = self._clip_of(a.sound)

        def apply(p):
            if self._replacement(p, was):
                raise EditorError(tr("Another sound that plays this clip already has new audio. Remove that audio "
                                     "first."))
            self._replacement(p, sid).target = was
        return {**self._edit("shared clip", apply), "source": str(was)}

    def own_clips(self, items):
        """own_clip on several slots ([{source, sound}]), as one undo step. A slot that can't take it (no new audio, a
        clip of its own already) stays as it is. The answer's `sources`: {slot: the slot it moved to}."""
        from .addition import sound_clip
        self._not_hd1()
        self.require_game()
        moved = {}

        def apply(p):
            own = {a.sound for a in p.additions if a.kind == "own"}
            for it in items:
                sid, snd = self._source(it["source"]), self._object_id(it["sound"])
                r = self._replacement(p, sid)
                if r and snd not in own and sound_clip(self.ix, snd) == sid:
                    (new,) = self._new_ids(p, 1)
                    p.additions.append(Addition("own", sound=snd, source=new))
                    r.target = new
                    own.add(snd)
                    moved[str(sid)] = str(new)
        return {**self._edit("own clips", apply), "sources": moved}

    def shared_clips(self, sources):
        """shared_clip on several slots, as one undo step. A slot stays as it is where another sound that plays the
        clip has new audio. The answer's `sources`: {slot: the slot it moved to}."""
        self.require_game()
        moved = {}

        def apply(p):
            added = self._added()
            for source in sources:
                sid = self._source(source)
                a = added.get(sid)
                if a and a.kind == "own" and not self._replacement(p, was := self._clip_of(a.sound)):
                    self._replacement(p, sid).target = was
                    moved[str(sid)] = str(was)
        return {**self._edit("shared clips", apply), "sources": moved}

    @staticmethod
    def _object_id(v) -> int:
        try:
            return int(v)
        except (TypeError, ValueError, OverflowError):
            raise EditorError(f"{v!r} isn't an object ID") from None

    def _rep(self, sid) -> Replacement:
        try:
            key = int(sid)
        except (TypeError, ValueError, OverflowError):
            raise EditorError(f"{sid!r} isn't a sound ID") from None
        r = self._sources().get(key)
        if not r:
            raise EditorError(tr("Slot {id} has no new audio").format(id=sid))
        return r

    # --- what the project works on: its list of Index items and archives (project.py, "library")
    def _part_sounds(self, cue_id: str) -> frozenset:
        """The sounds of one part of a listed item (kept: a bank's can run to thousands)."""
        if cue_id not in self._cue_sets:
            try:
                if cue_id.startswith("hd1:"):
                    if not self.hd1:
                        raise KeyError(cue_id)
                    self.hd1.categories(i18n.language())
                    self._cue_sets[cue_id] = frozenset(int(s) for s in self.hd1.view(cue_id)["slots"])
                else:
                    self._cue_sets[cue_id] = frozenset(self.lib.cue_sources(cue_id))
            except (KeyError, ValueError):
                self._cue_sets[cue_id] = frozenset()
        return self._cue_sets[cue_id]

    def _hd1p(self, p: Project | None = None) -> bool:
        """Whether a project (the open one) makes a mod for Helldivers 1."""
        p = p or self.project
        return bool(p) and p.game == "hd1"

    def _not_hd1(self):
        """Refuses what only a Helldivers 2 build can hold (hd1_build bakes gain and fades into new audio, no more)."""
        if self._hd1p():
            raise EditorError(tr("A Helldivers 1 mod can't hold this"))

    def _lookup(self, iid):
        """An item of either game's Library by its id. KeyError when there is none."""
        if str(iid).startswith("hd1:"):
            if not self.hd1:
                raise KeyError(iid)
            self.hd1.categories(i18n.language())
            return self.hd1.item(str(iid))
        return self.lib.item(iid)

    def _listed(self, ids) -> tuple[dict[str, frozenset], list[str]]:
        """({part cue id: its sounds} over these items, the ids this game version has nothing for)."""
        parts, missing = {}, []
        for iid in ids:
            try:
                item = self._lookup(iid)
            except KeyError:
                missing.append(iid)
                continue
            for part in item["parts"]:
                parts[part["cue"]] = self._part_sounds(part["cue"])
        return parts, missing

    def _listed_banks(self, p: Project) -> set[int]:
        """The banks of what a project lists, where a build puts its sounds (build.reach)."""
        return self.lib.banks(p.library or []) if self.lib and not p.every_bank else set()

    def _homes(self, sids, covered=()) -> list[str]:
        """The items and archives these sounds belong to, in the Index's order, leaving out the sounds in
        `covered` (what the project lists already)."""
        covered, homes = set(covered), []
        for sid in sids:
            if sid in covered:
                continue
            home = self.lib.home(sid)
            if home and home not in homes:
                homes.append(home)
                covered |= self.lib.item_sources(home)
        order = self.lib.order
        return sorted(homes, key=lambda i: (i not in order, order.get(i, 0), i))

    def _resolved(self, r: Replacement) -> int | None:
        """The game's sound a replacement is listed by: its target as this game version has it, or for an added
        clip its anchor; None for a target the game no longer has."""
        if self._hd1p():
            return r.target if self.hd1 and self.hd1.has(r.target) else None
        if r.target in self._added():
            return self._anchor(r.target)
        try:
            return self.ix.resolve(r.target)
        except KeyError:
            return None

    def _cover(self, p: Project):
        """Keeps the list in step with the replacements: what a project replaces, it lists, so the Editor shows it.
        A replacement in a slot nothing on the list holds adds the piece of music, sound set or archive it belongs
        to (skipping a transition the project doesn't list yet, importing a mod's patch), and so does Make-Up Gain on
        an Original (a mod's gain, imported)."""
        if p.library is None or not self.lib or self._hd1p(p):  # a Helldivers 1 project replaces only what it lists
            return
        parts = self._listed(p.library)[0].values()
        gained = [s for s in map(self._target, p.gains) if self.ix.banks_for(s)]
        loose = [s for s in [*map(self._resolved, p.replacements), *gained]
                 if s is not None and not any(s in part for part in parts)]
        if loose:
            p.library = [*p.library, *(h for h in self._homes(loose) if h not in p.library)]

    def _adopt(self, p: Project):
        """A project from before projects listed what they work on gets its list: the piece of music, sound set or
        archive each of its replacements belongs to. It needs the game, so until that is read there is no list.
        A sound set the Index has renamed since the list was written goes by its new name, and one it has split goes
        by the sets it became."""
        if p.library is None and self.lib:
            p.library = []
            self._cover(p)
        elif p.library and self.lib and any(i in self.lib.renamed or i in self.lib.split for i in p.library):
            p.library = list(dict.fromkeys(x for i in p.library for x in self.lib.now(i)))

    def _list_name(self, iid) -> str:
        """An item as the Editor's list shows it, telling an archive from the sound set it is named after."""
        it = self._lookup(iid)
        # an archive named by its ID ("Archive <id>", `id_name`) says so already
        if "archive" in it and not it.get("id_name"):
            return tr("{name} (archive {archive})").format(name=it["full"], archive=it["archive"])
        return it["full"]

    def library_add(self, items):
        """Adds Index items and archives to what the project works on. From then on the Editor shows them. The same
        bank is never listed twice: a sound set or archive whose banks the list has already (a weapon's set and its
        archive, or two archives with the same bank) isn't added, and one that shares only some is; the answer's
        `notes` say so in a sentence each. Music goes by its cues and is always added."""
        self.require_game()
        ids = list(dict.fromkeys(str(i) for i in items))
        hd1 = self._hd1p(self._need_project())
        for i in ids:
            if i.startswith("hd1:") != hd1:  # a mod is for one game
                raise EditorError(tr("This project makes a mod for Helldivers 1. Add sounds of Helldivers 1.") if hd1
                                  else tr("Helldivers 1 sounds go into a Helldivers 1 project."))
            self.item(i)  # EditorError for one this game version doesn't have
        notes = []
        banks = lambda it: [x["cue"] for x in it["parts"] if x["cue"].startswith(("bank:", "streams:"))]

        def apply(p):
            held = {}  # a bank (or an archive's loose streams) -> the listed item that has it
            for iid in p.library or []:
                try:
                    for c in banks(self._lookup(iid)):
                        held.setdefault(c, iid)
                except KeyError:
                    continue  # this game version has nothing for it
            new = []
            for iid in ids:
                if iid in (p.library or []):
                    continue
                it = self._lookup(iid)
                mine = banks(it)
                have = [c for c in mine if c in held]
                owners = ", ".join(self._list_name(o) for o in dict.fromkeys(held[c] for c in have))
                if mine and len(have) == len(it["parts"]):
                    notes.append(tr("The sounds of {item} are already in the project, under {owners}.").format(
                        item=self._list_name(iid), owners=owners))
                    continue
                if have:
                    notes.append(ntr("{item} added. {n} of {total} banks was already in the project, under {owners}. "
                                     "Those sounds show under both.",
                                     "{item} added. {n} of {total} banks were already in the project, under {owners}. "
                                     "Those sounds show under both.", len(have)).format(
                        item=self._list_name(iid), n=len(have), total=len(mine), owners=owners))
                new.append(iid)
                for c in mine:
                    held.setdefault(c, iid)
            p.library = [*(p.library or []), *new]
        return {**self._edit("add", apply), "notes": notes}

    def library_remove(self, items):
        """Takes items off the project's list, and everything the project changes in their slots with them: the new
        audio, also in a slot that something still on the list has too (removed audio leaves the project whole,
        replacements lost or not; the app asks first), the takes, layers and clips added there, Make-Up Gain on the
        original audio, and the cue points and Soundtrack settings of their music. What the project no longer lists,
        a build never makes."""
        self.require_game()
        gone = {str(i) for i in items}

        def apply(p):
            sounds = self._gone_sounds(p, gone)
            drop = {id(r) for r in p.replacements if self._resolved(r) in sounds}
            pieces = self._gone_pieces(p, gone, sounds)
            p.library = [i for i in (p.library or []) if i not in gone]
            p.replacements = [r for r in p.replacements if id(r) not in drop]
            p.gains = {t: g for t, g in p.gains.items() if self._target(t) not in sounds}
            p.filters = {t: v for t, v in p.filters.items() if self._target(t) not in sounds}
            p.curves_off = {t for t in p.curves_off if self._target(t) not in sounds}
            p.soundtrack = {pid: piece for pid, piece in p.soundtrack.items() if pid not in pieces}
            self._tidy(p)       # added takes and clips whose audio went, and layers left without takes
            self._tidy_cues(p)  # cue points of segments with no new audio left
        return self._edit("unlist", apply)

    def library_remove_preview(self, items):
        """What library_remove would take with the items: the slots with new audio, and the files they play (the
        app asks before taking them)."""
        self.require_game()
        drop = self._unlisted(self._need_project(), {str(i) for i in items})
        return {"slots": len(drop), "files": list(dict.fromkeys(Path(r.audio).name for r in drop if not r.silence))}

    def _gone_sounds(self, p: Project, gone: set) -> set:
        """The sounds of the listed items in `gone`, whatever else on the list has them too."""
        return {s for part in self._listed(i for i in (p.library or []) if i in gone)[0].values() for s in part}

    def _unlisted(self, p: Project, gone: set) -> list:
        """The replacements that go when the items `gone` leave the list: every one in their slots."""
        sounds = self._gone_sounds(p, gone)
        return [r for r in p.replacements if self._resolved(r) in sounds]

    def _gone_pieces(self, p: Project, gone: set, sounds: set) -> set:
        """The pieces of music (Soundtrack settings, by playlist) that go with the items `gone`: their own, and any
        whose every slot is one of their sounds."""
        pieces = set()
        for iid in gone & set(p.library or []):
            try:
                parts = self.lib.item(iid)["parts"]
            except KeyError:
                continue
            for part in parts:
                if str(part["cue"]).isdigit() and int(part["cue"]) in p.soundtrack:
                    pieces.add(int(part["cue"]))
        for pid in set(p.soundtrack) - pieces:
            try:
                slots = {sid for segs in self._segment_slots(pid).values() for sid, _ in segs}
            except (KeyError, TypeError):
                continue
            if slots and slots <= sounds:
                pieces.add(pid)
        return pieces

    FACTS_SECONDS = 30  # how long project_state trusts what it found out about the project's folder

    def _folder_facts(self, p: Project) -> dict:
        """The project's folder, for the Project tab: whether it is the project's own, how many other projects are in
        it, where Move would put the project file (move_to, None in a folder of its own), and how many of the files
        it uses are outside it. project_state runs on every edit (a slider's every save), so what needs the disk is
        kept: the folder's facts until a file is added, removed or renamed in it (its time changes), the files' until
        the project uses others; either for FACTS_SECONDS at most. A folder changed in the last two seconds is read
        again each time, as Windows' file times move in steps of about 16 ms."""
        from . import projectfiles as pf
        folder, now, c = p.path.parent, time.monotonic(), self._facts
        try:
            stamp = folder.stat().st_mtime_ns
        except OSError:
            stamp = None
        if c.get("where") != (str(p.path), stamp) or now - c["where_at"] > self.FACTS_SECONDS \
                or stamp is None or time.time_ns() - stamp < 2_000_000_000:
            own = pf.own_folder(p.path)
            dest = None if own else pf.move_dest(p.path)
            c.update(where=(str(p.path), stamp), where_at=now, own_folder=own, folder_projects=len(pf.others(p.path)),
                     move_to=str(dest / f"{dest.name}.audi") if dest else None)
        rels = frozenset([*(f for r in p.replacements for f in p.files_of(r)), p.icon.get("image") or ""])
        if c.get("uses") != (str(p.path), rels) or now - c["uses_at"] > self.FACTS_SECONDS:
            used = {pf.norm(folder / rel) for rel in rels if isinstance(rel, str) and rel.strip()}
            c.update(uses=(str(p.path), rels), uses_at=now,
                     files_elsewhere=sum(1 for f in used if pf.inside(f, folder) is None and f.is_file()))
        return {k: c[k] for k in ("own_folder", "folder_projects", "move_to", "files_elsewhere")}

    def project_state(self):
        from .arsenal import icon_frame, slug
        from .audio import SILENCE_MS, duration_ms
        from .project import heard_ms
        from .build import zip_name
        real = self._need_project()
        self._adopt(real)
        p = self._shown()  # the slots as the Audio tab shows them: Main, or with the choice the Editing switch picks
        assignments, unresolved, added = {}, [], p.added()
        stats = {}  # each audio file's stat (None: not there), taken once: this runs after every edit

        def stat(path: Path):
            if (k := str(path)) not in stats:
                try:
                    stats[k] = path.stat()
                except OSError:
                    stats[k] = None
            return stats[k]
        hd1 = self._hd1p(p)
        for r in p.replacements:
            try:
                if hd1 and not (self.hd1 and self.hd1.has(r.target)):
                    raise KeyError(r.target)
                sid = self.ix.resolve(r.target) if self.ix and r.target not in added and not hd1 else r.target
            except KeyError:
                unresolved.append({"target": str(r.target), "audio": r.audio, "label": r.label})
                continue
            cues = self.catalog.cm.by_source.get(sid, []) if self.catalog else []
            audio = None if r.silence else p.audio_path(r)
            st = audio and stat(audio)
            exists = r.silence or st is not None
            file_ms = SILENCE_MS if r.silence else duration_ms(audio, st) if exists else None
            assignments[str(sid)] = {
                "target": str(r.target), "audio": r.audio, "label": r.label, "gain_db": r.gain_db,
                "fit_timing": r.fit_timing, "silence": r.silence, "exists": exists,
                # with the Waveform Suite's blocks, the fades are the first block's in and the last one's out
                "fade_in_ms": min(r.blocks, key=lambda b: b.at_ms).fade_in_ms if r.blocks else r.fade_in_ms,
                "fade_out_ms": max(r.blocks, key=lambda b: b.at_ms + b.length_ms).fade_out_ms if r.blocks else r.fade_out_ms,
                "start_ms": r.start_ms, "end_ms": r.end_ms, "delay_ms": r.delay_ms,
                "blocks": [asdict(b) for b in r.blocks], "layers": list(r.layers),
                "name": tr("Silence") if r.silence else Path(r.audio).name, "cues": [str(c) for c in cues],
                # what plays (its stretch after its delay), and the file's own length
                "duration_ms": heard_ms(r, file_ms), "file_ms": file_ms}
        by_file = {}  # a file -> the music segments that play it: where one slot's cue points can go too
        for sid, a in assignments.items():
            if not a["silence"]:
                by_file.setdefault(a["audio"], set()).update(self._segments_of(int(sid)))
        for a in assignments.values():
            a["file_segments"] = 0 if a["silence"] else len(by_file[a["audio"]])
        # what stops a build, as (kind, sentence): Project.problem_list's, and "unresolved", "same_sound",
        # "unreadable", "no_file" and "loudness" from here. The app goes by the kinds (problem_kinds)
        problems = p.problem_list(exists=lambda path: stat(path) is not None) + [("unresolved", tr(
            "{name}: sound {id} isn't in this version of the game (remove it, or replace another sound)").format(
                name=u["label"] or u["audio"] or tr("silence"), id=u["target"])) for u in unresolved]
        by_sound = {}
        for r in p.replacements:  # two targets can be one sound: a stream's file id and its source id
            by_sound.setdefault(self._target(r.target), {})[r.target] = r.label or r.audio or tr("silence")
        # (the same target twice, problems() names already)
        problems += [("same_sound", tr("{names} and {last} replace the same sound").format(
                         names=", ".join([*names.values()][:-1]), last=[*names.values()][-1]))
                     for names in by_sound.values() if len(names) > 1]
        problems += [("unreadable", tr("{name}: can't read the audio file ({file})").format(name=a["label"] or a["name"],
                                                                                          file=a["audio"]))
                     for a in assignments.values()
                     if a["exists"] and a["audio"] and not a["silence"] and not a["duration_ms"]]
        problems += [("no_file", tr("{name}: no audio file named").format(name=a["label"]) if a["label"]
                      else tr("a slot: no audio file named"))
                     for a in assignments.values() if not a["audio"] and not a["silence"]]
        if p.loudness_analysis:
            from . import akd
            if why := akd.unavailable():
                problems.append(("loudness", tr("Wwise loudness analysis: {why} (turn it off under Build options)").format(
                    why=why[:1].lower() + why[1:])))
        try:
            frame = icon_frame(p.icon)
        except ValueError:  # a hand-edited project file: the build names the problem
            frame = icon_frame()
        # the project's list: what the Editor shows. in_banks counts your audio in each bank it lists (a bank's
        # sounds are too many to send along, so the count stands in for them); outside is your audio that nothing
        # on the list holds
        library, missing, in_banks, outside = list(p.library or []), [], {}, []
        if self.lib:
            parts, missing = self._listed(library)
            mine = {int(s): self._anchor(int(s)) for s in assignments}  # an added clip is listed by its anchor
            inside = set()
            for cue, sounds in parts.items():
                got = {s for s, at in mine.items() if at in sounds}
                inside |= got
                if got and not cue.isdigit():
                    in_banks[cue] = len(got)
            outside = [s for s in assignments if int(s) not in inside]
        return {"repairs": p.repairs, "library": [i for i in library if i not in missing], "library_missing": missing, "in_banks": in_banks,
                "outside": outside,
                "path": str(p.path), "folder": str(p.path.parent), "name": p.name, "guid": p.guid,
                **self._folder_facts(p),
                "revision": self.revision, "version": p.version, "description": p.description, "icon": p.icon, "icon_frame": frame,
                "icon_sig": self._icon_sig(p),
                "mod_id": hd1_build.mod_id(p), "mod_id_default": hd1_build.default_mod_id(p), "authors": p.authors,
                "loudness_analysis": p.loudness_analysis, "every_bank": p.every_bank,
                "project_banks_only": p.project_banks_only, "patch_files": p.patch_files, "zip_mod": p.zip_mod,
                "build_folder": str(p.build_dir()), "build_folder_default": str(p.default_build_dir()),
                "zip_name": zip_name(p), "last_build": (last := _last_build(p.build_dir(), slug(p.name))),
                "game": p.game,
                "game_updated": (updated := bool(self.ix) and not hd1 and _game_updated(p, self.ix.game, last)),
                "rebuild": _rebuild(p, updated, last),
                "assignments": assignments, "unresolved": unresolved,
                "gains": {str(self._target(t)): db for t, db in p.gains.items()},
                "filters": {str(self._target(t)): v for t, v in p.filters.items()},
                "radio_off": sorted(p.radio_off), "radio_quieter": p.radio_quieter,
                "curves_off": sorted(str(self._target(t)) for t in p.curves_off), "curves": len(p.curves),
                "segment_overrides": {str(k): v for k, v in p.segment_overrides.items()},
                "texts": [{"table": str(t.table), "id": t.id, "text": t.text, "was": t.was} for t in p.texts],
                "additions": p.additions_json(), "stand_ins": self._stand_ins(p),
                "settings": len(p.settings), "notes": dict(p.notes),
                # changes when the settings do: the Audio tab fetches what is open again, for its Imported Settings
                "settings_key": f"{zlib.crc32(repr(sorted(p.settings.items())).encode()):08x}" if p.settings else "",
                "soundtrack": {str(k): v.to_json() for k, v in p.soundtrack.items()}, "tabs": p.tabs,
                **self._options_state(real),
                "problems": [text for _, text in problems], "problem_kinds": [kind for kind, _ in problems],
                "can_undo": bool(self.undo_stack), "can_redo": bool(self.redo_stack),
                "unsaved": self.unsaved_since is not None,
                "undo_label": self.undo_stack[-1][0] if self.undo_stack else None,
                "redo_label": self.redo_stack[-1][0] if self.redo_stack else None,
                # the History list: the edits done, oldest first, and those undone, the next one to redo first,
                # each with when it was made (ms), and when the project was opened
                "history": [e[0] for e in self.undo_stack], "history_at": [e[2] for e in self.undo_stack],
                "future": [e[0] for e in reversed(self.redo_stack)],
                "future_at": [e[2] for e in reversed(self.redo_stack)], "opened_at": self.opened_at}

    # --- edits (each one is undoable and autosaves)
    # what changes slots (the Audio tab, the waveforms): with a group picked, these go where each slot belongs
    CHOICE_EDITS = {"assign", "fill", "paste", "move", "silence", "skip", "unassign", "update", "match", "curve", "gain",
                    "filters", "fades", "trim", "edit", "segment"}
    # what changes the sounds themselves: the base mod's alone, refused while a group is picked
    MAIN_ONLY = {"add take", "add layer", "own clip", "shared clip", "own clips", "shared clips"}

    def _edit(self, label, fn):
        """One undoable edit: fn(project) changes it. With a group picked in the Audio tab, a change to slots
        (CHOICE_EDITS) is made on the project with the picks, and options.capture puts each slot it changed where it
        belongs (the picked option of its group, or where new slots go); anything else changes the base mod."""
        from . import options
        with self.lock:
            p = self._need_project()
            self._adopt(p)  # before the edit, so undoing it doesn't take the list away again
            before = p.to_json()
            try:
                self._shown()  # picks an undo left without their group go here
                if self.picks and label in self.MAIN_ONLY:
                    raise EditorError(tr("Go back to the base mod to add takes or layers, or to isolate audio"))
                if self.picks and label in self.CHOICE_EDITS:
                    view = self._shown()
                    was = options.copy(view)
                    fn(view)
                    self._tidy_cues(view)
                    self._cover(view)
                    p.library = view.library  # a slot only an option replaces gets its item listed too
                    shared = {(x["a"], x["b"]) for x in self._shared_banks(p)}
                    try:
                        grown = options.capture(p, self.picks, self.target, was, view, self._target)
                    except options.OptionError as e:
                        raise EditorError(str(e)) from None
                    if grown:
                        self._no_new_sharing(p, shared, grown)
                else:
                    fn(p)
                    self._tidy(p)
                    self._tidy_cues(p)
                    self._cover(p)
            except BaseException:
                self.project = Project.from_json(before, p.path)  # an edit that fails half-way changes nothing
                self._view = None
                raise
            self._view = None
            if p.to_json() != before:
                try:
                    self._store(p)
                except OSError as e:  # memory and the file stay the same: the edit didn't happen
                    self.project = Project.from_json(before, p.path)
                    raise EditorError(_unsaved(e, p.path)) from None
                self.revision += 1
                self.undo_stack.append((label, before, _now_ms()))
                del self.undo_stack[:-UNDO_LIMIT]
                self.redo_stack.clear()
            return self.project_state()

    def _no_new_sharing(self, p: Project, had: set, grown: set):
        """Refuses an edit that put slots into a group (grown) where they share a bank with another group's: in
        Helldivers 2 mod managers one of them would lose there, whatever players pick."""
        for x in self._shared_banks(p):
            if (x["a"], x["b"]) in had or not {x["a"], x["b"]} & grown:
                continue
            mine = x["a"] if x["a"] in grown else x["b"]
            other = next(g.name for g in p.groups if g.id == (x["b"] if mine == x["a"] else x["a"]))
            name = next(g.name for g in p.groups if g.id == mine)
            raise EditorError(tr("This slot's bank already has sounds of the group {other}. Two groups can't change one "
                                 "bank in Helldivers 2 mod managers: change it in {other} instead, or in the base mod. "
                                 "(It would have gone into {name}.)").format(other=other, name=name))

    def _restore(self, d):
        self.revision += 1
        self._view = None
        self.project = Project.from_json(d, self.project.path)
        floor = self.version_floor.get(self.project.guid, 0)  # a build moved it on: undo doesn't take that back
        self.project.version = max(self.project.version, floor)
        self.project.built_for = self.built_for.get(self.project.guid, self.project.built_for)
        self.project.built_from = self.built_from.get(self.project.guid, self.project.built_from)
        self._store(self.project)

    def undo(self):
        with self.lock:
            self._need_project()
            if self.undo_stack:
                self._step(self.undo_stack, self.redo_stack)
            return self.project_state()

    def redo(self):
        with self.lock:
            self._need_project()
            if self.redo_stack:
                self._step(self.redo_stack, self.undo_stack)
            return self.project_state()

    def history_go(self, steps):
        """Undoes (steps below 0) or redoes (above 0) that many edits at once: the History list going to one of
        them. Each edit moves from one stack to the other as Undo and Redo would move it, and the project is restored
        and saved once. A project file that can't be saved keeps everything as it was."""
        with self.lock:
            self._need_project()
            src, dst = (self.undo_stack, self.redo_stack) if steps < 0 else (self.redo_stack, self.undo_stack)
            n = min(abs(int(steps)), len(src))
            if not n:
                return self.project_state()
            before = self.project.to_json()
            cur, moved = before, []
            for label, d, at in reversed(src[-n:]):
                moved.append((label, cur, at))
                cur = d
            try:
                self._restore(cur)
            except OSError as e:
                self.project, self._view = Project.from_json(before, self.project.path), None
                raise EditorError(_unsaved(e, self.project.path)) from None
            del src[-n:]
            dst.extend(moved)
            return self.project_state()

    def _step(self, src, dst):
        """Moves one step from src to dst (undo or redo). A project file that can't be saved keeps both as they were."""
        label, d, at = src[-1]
        now = self.project.to_json()
        try:
            self._restore(d)
        except OSError as e:
            self.project, self._view = Project.from_json(now, self.project.path), None
            raise EditorError(_unsaved(e, self.project.path)) from None
        src.pop()
        dst.append((label, now, at))

    def _relative(self, p: Project, audio) -> str:
        from .audio import duration_ms
        if not isinstance(audio, (str, os.PathLike)) or not str(audio).strip():
            raise EditorError(tr("Choose an audio file"))
        audio = Path(audio)
        if not audio.is_absolute():
            raise EditorError(tr("{path} isn't a full path").format(path=audio))
        if not audio.exists():
            raise EditorError(tr("{path} wasn't found").format(path=audio))
        if audio.suffix.lower() not in AUDIO_TYPES or audio.is_dir():
            raise EditorError(tr("{file} is not an audio file Audiodiver can read").format(file=audio.name))
        if not duration_ms(audio):  # unreadable or empty: refused now, not at the next build
            raise EditorError(tr("Can't read the audio in {file}").format(file=audio.name))
        try:
            return audio.resolve().relative_to(p.path.parent.resolve(), walk_up=True).as_posix()
        except ValueError:  # another drive
            return str(audio.resolve())

    def _target(self, t: int) -> int:
        """The source a replacement's target plays now; the same id when this game version no longer has it (such a
        replacement stays in the project, listed as unresolved, until it is removed)."""
        if not self.ix or t in self._added() or self._hd1p():
            return t
        try:
            return self.ix.resolve(t)
        except KeyError:
            return t

    def _source(self, s, either=False) -> int:
        """A source id the UI sends, as the source it plays in this game version. either: from the Library of either
        game (what a copy takes its original from), not only the project's."""
        try:
            sid = int(s)
        except (TypeError, ValueError, OverflowError):
            raise EditorError(f"{s!r} isn't a sound ID") from None
        if self._hd1p() and not either:
            if self.hd1 and self.hd1.has(sid):
                return sid
            raise EditorError(tr("Sound {id} isn't in this version of Helldivers 1").format(id=sid))
        if not self.ix or sid in self._added() or (self.hd1 and self.hd1.has(sid)):
            return sid
        try:
            return self.ix.resolve(sid)
        except KeyError:
            raise EditorError(tr("Sound {id} isn't in this version of the game").format(id=sid)) from None

    def _set(self, p: Project, sid: int, audio: str, label=None):
        rel = self._relative(p, audio)
        current = {self._target(r.target): r for r in p.replacements}
        if sid in current:
            r = current[sid]
            if r.silence:  # a file in place of silence: its timing follows the file again, as for any new file
                r.silence, r.fit_timing = False, True
            if r.audio != rel:  # where another file started and ended means nothing for this one
                r.start_ms = r.end_ms = r.delay_ms = 0.0
                r.blocks = []
            r.audio, r.label = rel, label if label is not None else Path(audio).stem
        else:
            p.replacements.append(Replacement(target=sid, audio=rel, label=label or Path(audio).stem))

    def assign(self, source, audio, label=None):
        self.require_game()
        sid = self._source(source)
        return self._edit("assign", lambda p: self._set(p, sid, audio, None if label is None else str(label)))

    def fill(self, cue_id, files, only_empty=False, start_source=None):
        """Assigns files, in file-name order, to a cue's slots (play order; skips never-heard, locked and absent slots).
        only_empty keeps existing assignments; start_source starts at that slot (dropping an album on slot #3)."""
        cue = self.cue(cue_id, mine=True)
        targets = [s["source"] for seg in cue["segments_detail"] for st in seg["stems"] for s in st["slots"]
                   if not s["unused"] and not s["locked"] and not s.get("absent")]
        targets = list(dict.fromkeys(targets))
        if start_source is not None and str(start_source) in targets:
            targets = targets[targets.index(str(start_source)):]
        return self.fill_sources(targets, files, only_empty)

    def fill_sources(self, sources, files, only_empty=False):
        """Assigns files to sources in order, as one undo step. Files go in natural file-name order ("Track 2"
        before "Track 10"), whatever order a picker or a drop gave them in. Fills a whole multi-part piece too."""
        from .audio import natural
        self.require_game()
        if not isinstance(files, list) or not isinstance(sources, list):
            raise EditorError(tr("Choose the files and the slots to fill"))
        files = sorted((str(f) for f in files), key=natural)
        targets = list(dict.fromkeys(self._source(s) for s in sources))  # stream ids and old ids as the sounds they are

        def apply(p):
            taken = set(self._sources()) if only_empty else set()
            free = [t for t in targets if t not in taken]
            for sid, f in zip(free, files):
                self._set(p, sid, f)
        return self._edit("fill", apply)

    def _replacement(self, p, sid):
        return next((r for r in p.replacements if self._target(r.target) == sid), None)

    def copy_audio(self, pairs, original=False, names=None):
        """Gives each target slot the audio of another slot ([[from, to], ...]), as one undo step: copy and paste. A
        slot with new audio gives that and its settings. One without, or every one with `original` (a copy from the
        Library, which shows the originals), gives the original audio, from either game; `names` labels those by source."""
        self._need_project()
        self.require_game()
        if not isinstance(pairs, list) or not all(isinstance(x, (list, tuple)) and len(x) == 2 for x in pairs):
            raise EditorError("Copy needs pairs of slots, from and to")
        names = names if isinstance(names, dict) else {}
        pairs = [(self._source(a, either=True), self._source(b), str(a)) for a, b in pairs]
        kept = {a: self._kept_original(a) for a, b, _ in pairs if a != b and (original or not self._replacement(self._shown(), a))}

        def apply(p):
            for a, b, shown in pairs:
                if a == b:
                    continue
                if a in kept:
                    self._set(p, b, str(kept[a]), names.get(shown))
                    continue
                src = self._replacement(p, a)
                dst = self._replacement(p, b)
                if not dst:
                    dst = Replacement(target=b, audio=src.audio)
                    p.replacements.append(dst)
                dst.audio, dst.label, dst.gain_db, dst.fit_timing, dst.silence = \
                    src.audio, src.label, src.gain_db, src.fit_timing, src.silence
                dst.fade_in_ms, dst.fade_out_ms = src.fade_in_ms, src.fade_out_ms
                dst.start_ms, dst.end_ms, dst.delay_ms = src.start_ms, src.end_ms, src.delay_ms
                dst.blocks = [replace(b, curve=[list(p) for p in b.curve]) for b in src.blocks]
        return self._edit("paste", apply)

    def original_file(self, source) -> str:
        """The original audio of a slot (of either game) as a file kept in the project, as Copy keeps it: the full
        path, for the Waveform Suite to paste a copied slot's original in as a block."""
        self._need_project()
        self.require_game()
        return str(self._kept_original(self._source(source, either=True)))

    def _kept_original(self, sid: int) -> Path:
        """The original audio of a slot as a file in the project (audio/copied), which the cache can't take away. A clip
        of Helldivers 2 stays the .wem the game has, which a build puts in unchanged (a Helldivers 1 build decodes it);
        Helldivers 1 has no WEM files."""
        from_hd1 = bool(self.hd1 and self.hd1.has(sid))
        if not from_hd1 and sid in self._added():
            if (was := self._original(sid)) is None:
                raise EditorError(tr("A new take has no original audio"))
            sid = was
        out = self.project.path.parent / "audio" / "copied" / (f"hd1-{sid:x}.wav" if from_hd1 else f"{sid}.wem")
        if out.exists():
            return out
        try:
            data = self.hd1.wav(sid).read_bytes() if from_hd1 else self.ix.wem(sid)
        except KeyError:  # a "No audio" slot: the game's data names it, no file holds it
            raise EditorError(tr("Sound {id} has no audio in the game files").format(id=sid)) from None
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(f".{out.name}.saving")
            tmp.write_bytes(data)
            tmp.replace(out)
        except OSError as e:
            raise EditorError(tr("The copied audio couldn't be saved: {why}").format(why=os_error(e))) from None
        return out

    def swap(self, a, b):
        """Swaps the audio and settings of two slots, as one undo step; an empty slot takes the other's audio
        (moving it). For reordering after a fill."""
        self.require_game()
        sa, sb = self._source(a), self._source(b)

        def apply(p):
            ra, rb = self._replacement(p, sa), self._replacement(p, sb)
            if ra:
                ra.target = sb
            if rb:
                rb.target = sa
        return self._edit("move", apply)

    def silence(self, sources, keep_timing=False, label="silence"):
        """Replaces sources with the built-in silence, as one undo step. keep_timing=False fits the timing to it, so
        the game moves straight on (skipping a transition, or a stinger that would play over your music); True keeps
        the game's timing, so the slot is silent for as long as the game's audio would play (muting one layer)."""
        self._need_project()
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to silence"))
        sids = [self._source(s) for s in sources]

        def apply(p):
            for sid in sids:
                r = self._replacement(p, sid)
                if not r:
                    r = Replacement(target=sid, audio="")
                    p.replacements.append(r)
                r.audio, r.label, r.silence, r.gain_db, r.fit_timing = "", "", True, 0.0, not keep_timing
                r.blocks = []
        return self._edit(label, apply)

    def skip(self, sources):
        """Silence that moves straight on: for transitions and stingers that would otherwise play the game's audio
        between or over yours."""
        return self.silence(sources, keep_timing=False, label="skip")

    def unassign(self, sources):
        """Takes the new audio off slots. An id the game no longer has (an unresolved target) is taken off too:
        that is how such a replacement leaves the project."""
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to clear"))
        try:
            sids = {int(s) for s in sources}
        except (TypeError, ValueError, OverflowError):
            raise EditorError("Those aren't sound IDs") from None
        if self.ix:
            sids |= {self._target(s) for s in sids}

        def apply(p):
            p.replacements = [r for r in p.replacements if r.target not in sids and self._target(r.target) not in sids]
        return self._edit("unassign", apply)

    @staticmethod
    def _field(k, v):
        """A slot setting from the UI, checked: Make-Up Gain is a finite number of dB in the slider's range."""
        if k == "gain_db":
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise EditorError("Make-Up Gain is a number of dB")
            g = float(v)
            if not math.isfinite(g) or not GAIN_DB[0] <= g <= GAIN_DB[1]:
                raise EditorError(tr("Make-Up Gain goes from {low} to {high} dB").format(low=f"{GAIN_DB[0]:+g}",
                                                                                       high=f"{GAIN_DB[1]:+g}"))
            return g
        if k == "fit_timing":
            if not isinstance(v, bool):
                raise EditorError("Fit timing is on or off")
            return v
        if v is not None and not isinstance(v, str):
            raise EditorError("A slot's label is text")
        return v or ""  # label

    def update(self, source, **fields):
        bad = set(fields) - {"gain_db", "fit_timing", "label"}
        if bad:
            raise EditorError(f"Unknown fields {sorted(bad)}")
        checked = {k: self._field(k, v) for k, v in fields.items()}  # all checked before any is changed

        def apply(p):
            r = self._rep(source)
            for k, v in checked.items():
                setattr(r, k, v)
        return self._edit("update", apply)

    def update_many(self, sources, **fields):
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to change"))
        checked = {k: self._field(k, v) for k, v in fields.items() if k in ("gain_db", "fit_timing")}

        def apply(p):
            for s in sources:
                r = self._rep(s)
                for k, v in checked.items():
                    setattr(r, k, v)
        return self._edit("update", apply)

    def match_loudness(self, sources):
        """Make-Up Gain that makes the new audio of each slot as loud as its original (loudness.match_gain), in steps
        of 0.5 dB, as one undo step; the project state comes back with `matched` ({source: dB}). Silence, a new take
        (no original) and audio without sound keep their gain."""
        from . import loudness
        self.require_game()
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to match"))
        p = self._need_project()
        reps, gains = self._sources(), {}
        for sid in dict.fromkeys(self._source(s) for s in sources):
            r = reps.get(sid)
            if not r or r.silence or not p.audio_path(r).exists():
                continue
            try:
                db = loudness.match_gain(self.vanilla_wav(sid), p.audio_path(r))
            except (EditorError, subprocess.CalledProcessError):
                continue
            if db is not None:
                gains[sid] = max(GAIN_DB[0], min(GAIN_DB[1], round(db * 2) / 2))
        if not gains:
            raise EditorError(tr("Nothing to match: no slot here has new audio and an original, both with sound"))

        def apply(p):
            for sid, db in gains.items():
                self._rep(sid).gain_db = db
        st = self._edit("match", apply)
        st["matched"] = {str(s): db for s, db in gains.items()}
        return st

    def keep_curve(self, sources, keep):
        """Whether the clips of these slots keep the game's volume curves and fades on music tracks
        (Project.curves_off), as one undo step."""
        self._not_hd1()
        self.require_game()
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to change"))
        sids = [self._source(s) for s in sources]

        def apply(p):
            p.curves_off = {t for t in p.curves_off if self._target(t) not in sids}
            if not keep:
                p.curves_off |= set(sids)
        return self._edit("curve", apply)

    def original_gain(self, sources, gain_db):
        """Make-Up Gain on the original audio of slots (Project.gains), as one undo step; 0 takes it off."""
        self._not_hd1()
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to change"))
        db = self._field("gain_db", gain_db)
        self._need_project()
        sids = [self._source(s) for s in sources]

        def apply(p):
            for sid in sids:
                for t in [t for t in p.gains if self._target(t) == sid]:  # a stream's file id and its source are one sound
                    del p.gains[t]
                if db:
                    p.gains[sid] = db
        return self._edit("gain", apply)

    def filters_set(self, sources, lowpass=None, highpass=None):
        """Low-Pass and High-Pass on slots (Project.filters), with new audio or without, as one undo step. None leaves
        that filter as it is; both at 0 take the slot off the list."""
        self._not_hd1()
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to change"))
        for v in (lowpass, highpass):
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100):
                raise EditorError("A filter is a whole number from 0 to 100")
        self._need_project()
        sids = [self._source(s) for s in sources]

        def apply(p):
            for sid in sids:
                had = next((p.filters.pop(t) for t in [t for t in p.filters if self._target(t) == sid]), [0, 0])
                kept = [had[0] if lowpass is None else lowpass, had[1] if highpass is None else highpass]
                if any(kept):
                    p.filters[sid] = kept
        return self._edit("filters", apply)

    def fades_set(self, sources, fade_in_ms=None, fade_out_ms=None):
        """Fades on the new audio of slots, as one undo step. None leaves that fade as it is."""
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to change"))
        for v in (fade_in_ms, fade_out_ms):
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= FADE_MS[1]):
                raise EditorError(tr("A fade is from 0 to {ms} ms").format(ms=FADE_MS[1]))
        self._need_project()
        sids = [self._source(s) for s in sources]

        def apply(p):
            for sid in sids:
                r = self._replacement(p, sid)
                if r and not r.silence and r.blocks:  # the Waveform Suite's: the first block fades in, the last out
                    if fade_in_ms is not None:
                        b = min(r.blocks, key=lambda b: b.at_ms)
                        b.fade_in_ms = min(float(fade_in_ms), b.length_ms - b.fade_out_ms)
                    if fade_out_ms is not None:
                        b = max(r.blocks, key=lambda b: b.at_ms + b.length_ms)
                        b.fade_out_ms = min(float(fade_out_ms), b.length_ms - b.fade_in_ms)
                elif r and not r.silence:
                    r.fade_in_ms = r.fade_in_ms if fade_in_ms is None else float(fade_in_ms)
                    r.fade_out_ms = r.fade_out_ms if fade_out_ms is None else float(fade_out_ms)
        return self._edit("fades", apply)

    def trim_set(self, source, start_ms=0, end_ms=0, delay_ms=0):
        """Where a slot's new audio starts and ends in its file (end 0: at the end) and the silence before it, as
        one undo step. All three at 0: the file as it is."""
        from .audio import duration_ms
        from .project import TRIM_MS
        for v in (start_ms, end_ms, delay_ms):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not TRIM_MS[0] <= v <= TRIM_MS[1]:
                raise EditorError(tr("Start, end and delay are from 0 to {ms} ms").format(ms=int(TRIM_MS[1])))
        self._need_project()
        sid = self._source(source)
        r = self._replacement(self._shown(), sid)
        if not r or r.silence:
            raise EditorError(tr("This slot has no new audio to trim"))
        length = duration_ms(self.project.audio_path(r))
        if length is None:
            raise EditorError(tr("{path} wasn't found").format(path=self.project.audio_path(r)))
        end = float(end_ms) if end_ms and end_ms < length - 0.5 else 0.0  # at the file's end: none
        if start_ms >= (end or length) - MIN_TRIM_MS:
            raise EditorError(tr("The audio must play for at least {ms} ms").format(ms=MIN_TRIM_MS))

        def apply(p):
            r = self._replacement(p, sid)
            r.start_ms, r.end_ms, r.delay_ms, r.blocks = float(start_ms), end, float(delay_ms), []
        return self._edit("trim", apply)

    def _edit_blocks(self, p: Project, sid, blocks, original=False, own=None):
        """The Waveform Suite's blocks for a slot, checked: (blocks, the slot's own file as (stored, path), its
        length in ms). A block's `audio` comes back as the project stores it, "" for the slot's own file. With
        `original` the slot's file is its original audio, kept in the project as Copy keeps it. A slot without new
        audio takes the file of its first block; with no blocks either, the file is None. own: the file a file
        target edits (a song of the Soundtrack), as (stored, path), in place of a slot's; sid is then None."""
        from .audio import duration_ms
        from .project import BLOCK_GAIN_DB, MAX_BLOCKS, MAX_CURVE, MAX_LAYERS, PITCH, TEMPO, TRIM_MS, Block, curve_points
        if not isinstance(blocks, list) or len(blocks) > MAX_BLOCKS:
            raise EditorError(tr("The Waveform Suite sends up to {n} blocks").format(n=MAX_BLOCKS))
        if not all(isinstance(b, dict) for b in blocks):
            raise EditorError("Each block is an object")
        r = self._replacement(p, sid) if sid is not None else None
        main = own  # the slot's own file, as stored, and where it is
        if own:
            pass
        elif original:
            self.require_game()  # the original comes from the game files
            path = self._kept_original(sid)
            main = (self._relative(p, path), path)
        elif r and not r.silence and r.audio:
            main = (r.audio, p.audio_path(r))
        lengths = {}

        def file_of(b) -> str:
            """The block's file as the project stores it ("" for the slot's own), checked."""
            a = b.get("audio")
            if a in (None, "") or (main and a == main[0]):
                if not main:
                    raise EditorError(tr("This slot has no new audio to edit"))
                return ""
            if not isinstance(a, str):
                raise EditorError("A block's audio is a path")
            rel = self._relative(p, a) if Path(a).is_absolute() else a
            if not Path(a).is_absolute() and not p.file(rel).is_file():
                raise EditorError(tr("{path} wasn't found").format(path=p.file(rel)))
            return "" if main and rel == main[0] else rel

        def length(rel) -> float:
            if rel not in lengths:
                f = main[1] if rel == "" else p.file(rel)
                if (lengths.setdefault(rel, duration_ms(f))) is None:
                    raise EditorError(tr("{path} wasn't found").format(path=f))
            return lengths[rel]

        def num(b, k, lo, hi, default=0.0):
            v = b.get(k, default)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise EditorError(tr("A block of the Waveform Suite is out of range ({what})").format(what=k))
            return float(v)
        def layer(b) -> int:
            v = num(b, "layer", 0, MAX_LAYERS - 1)
            if v != int(v):
                raise EditorError(tr("A block of the Waveform Suite is out of range ({what})").format(what="layer"))
            return int(v)

        def curve(b) -> list:
            got = curve_points(b.get("curve"))
            if got is None:
                raise EditorError(tr("A volume curve has up to {n} points, each a time and a level").format(n=MAX_CURVE))
            return got
        made = []
        for b in blocks:
            rel = file_of(b)
            start, end = num(b, "start_ms", *TRIM_MS), min(num(b, "end_ms", *TRIM_MS), length(rel))
            if end - start < MIN_TRIM_MS:
                raise EditorError(tr("The audio must play for at least {ms} ms").format(ms=MIN_TRIM_MS))
            tempo, pitch = num(b, "tempo", *TEMPO, 1.0), num(b, "pitch", *PITCH)
            span = (end - start) / tempo  # how long it plays on the time line
            f_in = min(num(b, "fade_in_ms", *FADE_MS), span)
            made.append(Block(start, end, num(b, "at_ms", *TRIM_MS), f_in,
                              min(num(b, "fade_out_ms", *FADE_MS), span - f_in), num(b, "gain_db", *BLOCK_GAIN_DB), rel,
                              layer(b), curve(b), tempo, pitch))
        if any(b.tempo != 1.0 or b.pitch for b in made):
            from . import wem
            if not wem.has_ffmpeg():
                raise EditorError(tr("Tempo and pitch need ffmpeg, which isn't installed"))
        if not main:  # a slot without new audio: the first block's file is the slot's
            if not made:
                return made, None, 0.0
            first = made[0].audio
            main = (first, p.file(first))
            lengths[""] = lengths[first]
            for b in made:
                b.audio = "" if b.audio == first else b.audio
        return made, main, length("")

    def _edit_track(self, p: Project, t):
        """One track of the Waveform Suite as a WAV mixed as a build would (audio.edited), or None when it plays
        nothing: t = {"source": a slot, or "file": a file the editor edits (a full path, or as the project stores
        it), "blocks", "original": the slot's file is its original, "with_original": the original plays along}."""
        from .audio import duration_ms, edited
        from .project import Block
        if not isinstance(t, dict):
            raise EditorError("A track is an object")
        blocks = t.get("blocks") or []
        if t.get("file"):
            f = Path(str(t["file"]))
            f = f if f.is_absolute() else p.file(str(t["file"]))
            if not f.is_file():
                raise EditorError(tr("{path} wasn't found").format(path=f))
            made, main, _ = self._edit_blocks(p, None, blocks, own=(self._relative(p, f), f))
        else:
            sid = self._source(t.get("source"))
            made, main, _ = self._edit_blocks(p, sid, blocks, t.get("original") is True)
            if t.get("with_original") is True:
                ref = Path(self.vanilla_wav(sid))
                made.append(Block(0.0, duration_ms(ref) or 0.0, audio=str(ref)))
                main = main or (str(ref), ref)
        return edited(main[1], made, p.file) if main and made else None

    @staticmethod
    def _mixed(wavs: list) -> Path:
        """Several 48 kHz 16-bit WAVs added up into one (the channels of the widest; mono goes to both sides),
        clipped at full scale as the build's mix would be, kept with the caches."""
        import hashlib
        import json
        import wave
        import numpy as np
        if len(wavs) == 1:
            return Path(wavs[0])
        key = hashlib.sha1(json.dumps([[str(w), Path(w).stat().st_mtime_ns] for w in wavs]).encode()).hexdigest()[:20]
        out = CACHE_DIR / "edits" / f"mix-{key}.wav"
        if out.exists():
            return out
        pcm = []
        for w in wavs:
            with wave.open(str(w)) as f:
                pcm.append(np.frombuffer(f.readframes(f.getnframes()), "<i2").astype(np.float32).reshape(-1, f.getnchannels()))
        ch = max(x.shape[1] for x in pcm)
        mix = np.zeros((max(len(x) for x in pcm), ch), np.float32)
        for x in pcm:
            mix[:len(x)] += x if x.shape[1] == ch else np.repeat(x, ch, axis=1)
        tmp = out.with_name(out.stem + ".partial.wav")
        out.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(tmp), "wb") as f:
            f.setnchannels(ch); f.setsampwidth(2); f.setframerate(48000)
            f.writeframes(np.clip(mix.round(), -32768, 32767).astype("<i2").tobytes())
        tmp.replace(out)
        return out

    def edit_export(self, tracks, path, fmt="wav24", rate=48000, channels=0, normalize=False):
        """The Waveform Suite's tracks (the lanes ticked: _edit_track) mixed into one audio file at `path`: fmt one
        of EDIT_EXPORTS, at `rate` Hz, in `channels` (0: those of the mix), turned up or down so the loudest moment
        reaches -1 dB when `normalize`. The project doesn't change. Returns the path written (its extension set by
        the format)."""
        import wave
        import numpy as np
        from . import wem
        p = self._need_project()
        if fmt not in EDIT_EXPORTS or rate not in (44100, 48000) or channels not in (0, 1, 2):
            raise EditorError("Unknown export settings")
        if not isinstance(tracks, list):
            raise EditorError("The tracks are a list")
        out = Path(str(path))
        if not out.is_absolute() or not out.parent.is_dir():
            raise EditorError(tr("{folder} is not a folder").format(folder=out.parent))
        wavs = [w for w in (self._edit_track(p, t) for t in tracks) if w]
        if not wavs:
            raise EditorError(tr("Nothing to export. Tick a layer with audio, or the original"))
        wav = self._mixed(wavs)
        ext, codec = EDIT_EXPORTS[fmt]
        out = out.with_suffix("." + ext)
        with wave.open(str(wav)) as w:
            have = w.getnchannels()
            peak = float(np.abs(np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.int32)).max(initial=0)) / 32768
        chain = [f"volume={10 ** (-1 / 20) / peak:.6f}"] if normalize and peak > 0 else []
        if channels and channels != have:  # mono to both sides at full level, stereo to mono as the average (as edited)
            chain.append("pan=stereo|c0=c0|c1=c0" if channels == 2 else "pan=mono|c0=0.5*c0+0.5*c1")
        try:
            subprocess.run([wem.FFMPEG, "-v", "error", "-y", "-i", str(wav), *(["-af", ",".join(chain)] if chain else []),
                            "-ar", str(rate), *codec, str(out)], capture_output=True, check=True)
        except subprocess.CalledProcessError as e:
            out.unlink(missing_ok=True)
            raise EditorError(tr("{file} couldn't be written: {why}").format(
                file=out.name, why=e.stderr.decode(errors="replace").strip()[-300:])) from None
        except OSError as e:
            raise EditorError(tr("{file} couldn't be written: {why}").format(file=out.name, why=os_error(e))) from None
        return {"path": str(out)}

    def edit_stretch(self, tempo, pitch, file=None, source=None):
        """A file (a full path, or as the project stores it) or a slot's original at another tempo and pitch
        (audio.stretched), so the Waveform Suite plays a block as a build makes it. Returns its path."""
        from .audio import stretched
        from .project import PITCH, TEMPO
        for k, v, (lo, hi) in (("tempo", tempo, TEMPO), ("pitch", pitch, PITCH)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise EditorError(tr("A block of the Waveform Suite is out of range ({what})").format(what=k))
        if file:
            f = Path(str(file))
            f = f if f.is_absolute() else self._need_project().file(str(file))
        else:
            f = Path(self.vanilla_wav(self._source(source)))
        if not f.is_file():
            raise EditorError(tr("{path} wasn't found").format(path=f))
        try:
            return {"path": str(stretched(f, float(tempo), float(pitch)))}
        except ValueError as e:
            raise EditorError(str(e)) from None
        except subprocess.CalledProcessError as e:
            raise EditorError(tr("{file} couldn't be read: {why}").format(
                file=f.name, why=(e.stderr or b"").decode(errors="replace").strip()[-300:])) from None

    def edit_render(self, file, blocks):
        """A file as the Waveform Suite's blocks make it (a song of the Soundtrack, before it is cut or put in a
        place), saved as a new file in the project: audio/edited/<name> (edited).wav, numbered when that is taken.
        The file it came from stays as it is. Returns the new file's full path."""
        import shutil
        p = self._need_project()
        wav = self._edit_track(p, {"file": file, "blocks": blocks})
        if not wav:
            raise EditorError(tr("Nothing to save. Add audio to the time line first"))
        folder = p.path.parent / "audio" / "edited"
        stem = Path(str(file)).stem
        stem = stem[:-len(" (edited)")] if stem.endswith(" (edited)") else stem.split(" (edited ")[0]
        out, n = folder / f"{stem} (edited).wav", 2
        while out.exists():
            out, n = folder / f"{stem} (edited {n}).wav", n + 1
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(wav, out)
        except OSError as e:
            raise EditorError(tr("{file} couldn't be written: {why}").format(file=out.name, why=os_error(e))) from None
        return {"path": str(out)}

    def edit_preview(self, file, blocks):
        """A file as the Waveform Suite's blocks make it, kept with the caches only (the slice tool's song while it
        is edited, before Cut saves it with edit_render). Returns the WAV's full path."""
        p = self._need_project()
        wav = self._edit_track(p, {"file": file, "blocks": blocks})
        if not wav:
            raise EditorError(tr("Nothing to save. Add audio to the time line first"))
        return {"path": str(wav)}

    def edit_merge(self, blocks, name="", source=None, file=None, original=False):
        """The Waveform Suite's Merge: blocks of one track (a slot's `source`, its `original` when that is edited, or
        a `file`), placed from 0, mixed as they play (gaps silent, overlaps added up) and saved as a new file in the
        project, audio/edited/<name> (merged).wav, numbered when that is taken. The editor puts one block of it in
        their place. Returns the new file's full path and length."""
        import shutil
        from .audio import duration_ms
        p = self._need_project()
        if not isinstance(blocks, list) or len(blocks) < 2:
            raise EditorError(tr("Select two blocks or more to merge"))
        t = {"file": file, "blocks": blocks} if file else {"source": source, "original": original is True, "blocks": blocks}
        wav = self._edit_track(p, t)
        if not wav:
            raise EditorError(tr("Nothing to save. Add audio to the time line first"))
        stem = _filename(str(name or Path(str(file or "")).stem or "audio"))[:80].strip() or "audio"
        folder = p.path.parent / "audio" / "edited"
        out, n = folder / f"{stem} (merged).wav", 2
        while out.exists():
            out, n = folder / f"{stem} (merged {n}).wav", n + 1
        try:
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(wav, out)
        except OSError as e:
            raise EditorError(tr("{file} couldn't be written: {why}").format(file=out.name, why=os_error(e))) from None
        return {"path": str(out), "duration_ms": duration_ms(out)}

    def edit_discard(self, paths):
        """The files Merge made that nothing kept: the Waveform Suite closed without applying, or the merged block
        undone or removed before it applied. Only merged files in the project's audio/edited are deleted; anything
        else is left as it is. Returns how many were deleted."""
        p = self._need_project()
        if not isinstance(paths, list):
            raise EditorError("The paths are a list")
        folder = (p.path.parent / "audio" / "edited").resolve()
        n = 0
        for x in paths:
            try:
                f = Path(str(x)).resolve()
            except (OSError, ValueError):
                continue
            if f.parent != folder or f.suffix.lower() != ".wav" or "(merged" not in f.name:
                continue
            try:
                f.unlink()
                n += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                log.warning("Couldn't delete %s: %s", f, e)
        return {"deleted": n}

    def edit_context(self, cue_id, segment, tracks, entry_marker=None, exit_marker=None):
        """A segment as the Waveform Suite has it, in its place in the music: the segment before it in play order,
        this one and the one after, mixed as the game hands over (render.Renderer), with the editor's tracks in
        place of those slots' audio and its cue points (None: the automatic ones). Nothing in the project changes.
        Returns the preview's path and length and where this segment starts, enters and exits in it (ms)."""
        from . import render
        p = self._need_project()
        r = self._renderer(cue_id, "mine")
        try:
            seg = int(segment)
        except (TypeError, ValueError, OverflowError):
            raise EditorError("A segment is a number") from None
        if seg not in r.segments:
            raise EditorError(tr("Segments {ids} aren't in this piece of music").format(ids=[seg]))
        if not isinstance(tracks, list):
            raise EditorError("The tracks are a list")
        for t in tracks:
            wav = self._edit_track(p, t)
            if wav and isinstance(t, dict) and t.get("source"):
                sid = self._source(t["source"])
                old = self._replacement(p, sid)
                r.mine[sid] = render.Mine(wav, old.gain_db if old else 0.0, old.fit_timing if old else True)
        cues = {k: float(v) for k, v in (("entry_marker", entry_marker), ("exit_marker", exit_marker))
                if isinstance(v, (int, float)) and not isinstance(v, bool)}
        r.overrides = {**r.overrides, seg: cues} if cues else {k: v for k, v in r.overrides.items() if k != seg}
        try:
            full = r.order(1)
            i = full.index(seg) if seg in full else -1
            order = full[max(0, i - 1):i + 2] if i >= 0 else [seg]
            layout = r.layout(None, 1, order)
            out = CACHE_DIR / "render" / f"context-{cue_id}.wav"
            render.write(out, r.stream(None, 1, layout), "preview")
        except (render.RenderError, subprocess.CalledProcessError) as e:
            raise EditorError(str(e)) from None
        k = order.index(seg)
        plan, start = layout[0][k][0], layout[1][k]
        return {"path": str(out), "duration_ms": round(layout[2], 1), "start_ms": round(start, 1),
                "entry_ms": round(start + plan.entry_ms, 1), "exit_ms": round(start + plan.exit_ms, 1),
                "before": k > 0, "after": k < len(order) - 1}

    def edit_set(self, source, blocks, original=False, label=None, layers=None):
        """The Waveform Suite's work on a slot, as one undo step: the blocks its new audio plays as (each a stretch
        of a file at a time of its own, with fades and a gain). A block plays the slot's file, or the file its `audio`
        names (a full path, or a path as the project stores it): several files can make one clip. original: the
        slot's file is its original audio, which becomes the new audio first (as a copy kept in the project, as Copy
        does). A slot without new audio takes the file of its first block. One block of the slot's file that only
        trims, moves and fades is kept as the stretch, delay and fades (the details panel's fades and older versions
        read those); no blocks, or one that is the whole file, is the file as it is. layers: the layers' names, from
        the top ("" for the default); None keeps them."""
        from .project import layer_names
        p = self._need_project()
        sid = self._source(source)
        names = None if layers is None else layer_names(layers)
        made, main, length_main = self._edit_blocks(self._shown(), sid, blocks, original)
        if not main:
            raise EditorError(tr("This slot has no new audio to edit"))
        plain = (len(made) == 1 and not made[0].audio and not made[0].gain_db and not made[0].curve
                 and made[0].tempo == 1.0 and not made[0].pitch)
        whole = plain and made[0].start_ms <= 0.5 and made[0].end_ms >= length_main - 0.5 and not (
            made[0].at_ms or made[0].fade_in_ms or made[0].fade_out_ms)
        name = None if label is None else str(label)

        def apply(proj):
            if original or not self._replacement(proj, sid) or self._replacement(proj, sid).silence:
                self._set(proj, sid, str(main[1]), name)
            r = self._replacement(proj, sid)
            r.start_ms = r.end_ms = r.delay_ms = r.fade_in_ms = r.fade_out_ms = 0.0
            r.blocks = []
            if names is not None:
                r.layers = names
            if not made or whole:
                return
            if plain:
                b = made[0]
                r.start_ms, r.end_ms, r.delay_ms = b.start_ms, 0.0 if b.end_ms >= length_main - 0.5 else b.end_ms, b.at_ms
                r.fade_in_ms, r.fade_out_ms = b.fade_in_ms, b.fade_out_ms
            else:
                r.blocks = made
        return self._edit("edit", apply)

    @staticmethod
    def _icon(p: Project, v) -> dict:
        """An icon from the UI, checked: its frame (only the keys it sets; the rest stay defaults) and the project's
        image. An image comes in through set_icon; here it can only be kept, or left out to go back to the default
        icon."""
        from .arsenal import FRAME_KEYS, icon_frame
        if not isinstance(v, dict):
            raise EditorError("The icon setting holds the frame; set an image with set_icon")
        given = {k: v[k] for k in FRAME_KEYS if k in v}
        try:
            frame = icon_frame(given)
        except ValueError as e:
            raise EditorError(f"Icon: {e}") from None
        out = {k: frame[k] for k in given}
        if v.get("image") and v["image"] == p.icon.get("image"):
            out["image"] = p.icon["image"]
        return out

    def _build_folder(self, p: Project, v) -> str:
        """A folder for this project's builds, as the project stores it: relative to the project file (absolute on
        another drive), or "" for the build folder next to it (also when that one is chosen by hand). It has to be
        a folder that exists, outside the game's own: Audiodiver never writes there."""
        from .game import in_game_folder
        if not v:
            return ""
        folder = Path(str(v))
        if not folder.is_absolute() or not folder.is_dir():
            raise EditorError(tr("{folder} is not a folder").format(folder=folder))
        folder = folder.resolve()
        if self.game_where["path"] and in_game_folder(folder, self.game_where["path"]):
            raise EditorError(tr("That folder is inside the game folder, and Audiodiver never writes there. Choose "
                                 "another folder, and import the ZIP in a mod manager."))
        if folder == p.default_build_dir().resolve():
            return ""
        try:
            return folder.relative_to(p.path.parent.resolve(), walk_up=True).as_posix()
        except ValueError:  # another drive
            return str(folder)

    def settings(self, **fields):
        """Changes what the build packages the mod as (name, version, description, icon, a new id or one given),
        where its builds go and whether they also save the patch files, and the tabs the project shows. Every value
        is checked before any is changed."""
        from . import akd
        bad = set(fields) - {"name", "version", "description", "icon", "build_folder", "guid", "loudness_analysis",
                             "every_bank", "project_banks_only", "patch_files", "zip_mod", "tabs", "radio_off",
                             "radio_quieter", "mod_id", "authors"}
        if bad:
            raise EditorError(f"Unknown setting {sorted(bad)[0]}")
        checked = {}
        for k, v in fields.items():
            if k in ("name", "description") and not isinstance(v, str):
                raise EditorError(f"The {k} is text")
            if k == "version":
                if isinstance(v, bool) or not isinstance(v, (int, float, str)) or not str(v).strip().isdigit() \
                        or not 1 <= int(str(v).strip()) <= 99999:
                    raise EditorError(tr("The version is a whole number from 1 to 99999"))
                v = int(str(v).strip())
            elif k == "guid" and v != "new":
                try:
                    v = str(uuid.UUID(str(v)))
                except ValueError:
                    raise EditorError(tr("That isn't a mod ID (a GUID like 3f2a…-…)")) from None
            elif k == "mod_id":  # "": the id made from the guid again
                if not isinstance(v, str) or (v := v.strip()) and not OBSIDIAN_ID.fullmatch(v):
                    raise EditorError(tr("A mod ID has up to 64 lowercase letters, digits, dots, dashes and underscores, such as name.mymod"))
            elif k == "authors":
                if not isinstance(v, list) or not all(isinstance(a, str) for a in v):
                    raise EditorError("The authors are a list of names")
                v = author_list(v)
            elif k == "loudness_analysis":
                if not isinstance(v, bool):
                    raise EditorError("Loudness analysis is on or off")
                if v and (why := akd.unavailable()):
                    raise EditorError(tr("Loudness analysis: {why}").format(why=why))
            elif k == "every_bank" and not isinstance(v, bool):
                raise EditorError("Every bank is on or off")
            elif k == "radio_off" and (not isinstance(v, list) or not set(v) <= set(FAMILIES)):
                raise EditorError("Those aren't voices with a radio filter")
            elif k == "radio_quieter" and not isinstance(v, bool):
                raise EditorError("The radio loudness is on or off")
            elif k == "project_banks_only" and not isinstance(v, bool):
                raise EditorError("Only the project's banks is on or off")
            elif k in ("patch_files", "zip_mod") and not isinstance(v, bool):
                raise EditorError("Patch files and the zipped mod are on or off")
            elif k == "tabs" and v is not None and (v := tab_list(v)) is None:
                raise EditorError("The tabs are some of " + ", ".join(TABS))
            checked[k] = v

        def apply(p):
            for k, v in checked.items():
                if k == "name":
                    p.name = v.strip() or p.name
                elif k == "version":
                    p.version = v
                    self.version_floor.pop(p.guid, None)  # set by hand: that is the version from now on
                elif k == "description":
                    p.description = v.strip()
                elif k == "icon":
                    p.icon = self._icon(p, v)
                elif k == "build_folder":  # None: back to the build folder next to the project file
                    p.build_folder = self._build_folder(p, v)
                elif k == "guid":  # "new": a mod of its own from now on (a copied project, a fork)
                    p.guid = str(uuid.uuid4()) if v == "new" else v
                    if v == "new":
                        p.mod_id = ""  # a Helldivers 1 mod's id given by hand would keep it the same mod
                elif k == "mod_id":
                    p.mod_id = "" if v == hd1_build.default_mod_id(p) else v
                elif k == "authors":
                    p.authors = v
                elif k == "loudness_analysis":
                    p.loudness_analysis = v
                elif k == "every_bank":
                    p.every_bank = v
                elif k == "project_banks_only":
                    p.project_banks_only = v
                elif k == "radio_off":
                    p.radio_off = set(v)
                elif k == "radio_quieter":
                    p.radio_quieter = v
                elif k == "patch_files":
                    p.patch_files = v
                elif k == "zip_mod":
                    p.zip_mod = v
                elif k == "tabs":  # None: as Settings says again
                    p.tabs = v
        return self._edit("tabs" if set(checked) == {"tabs"} else "settings", apply)

    def set_note(self, key, project_text):
        """Writes the open project's note on one thing (notes.py's keys); "" removes it. One undoable edit. Returns
        the project."""
        from . import notes
        try:
            notes.check(key, project_text)
        except ValueError as e:
            raise EditorError(str(e)) from None
        self._need_project()

        def apply(p):
            kept = notes.check(key, project_text)[1]
            if kept:
                p.notes[key] = kept
            else:
                p.notes.pop(key, None)
        return {"project": self._edit("note", apply)}

    # --- global notes (notes.py): every project's and the Library's, in notes.json in a folder the person picks
    def notes_folder(self) -> Path:
        """Where the global notes file is: the folder Settings ▸ System chose, else the core's settings folder."""
        chosen = load_settings().get("notes_folder")
        return Path(chosen) if chosen else SETTINGS_FILE.parent

    def _read_global(self, folder: Path | None = None) -> dict[str, str]:
        from . import notes
        path = (folder or self.notes_folder()) / notes.FILE
        try:
            return notes.read_file(path, blank=True)
        except (OSError, ValueError):
            raise EditorError(tr("{file} can't be read, so global notes can't be shown or saved. Fix or move the file, "
                                 "or choose another folder in Settings ▸ System.").format(file=path)) from None

    def _write_global(self, folder: Path, got: dict[str, str]):
        from . import notes
        try:
            folder.mkdir(parents=True, exist_ok=True)
            write_whole(folder / notes.FILE, notes.file_json(got))
        except OSError as e:
            raise EditorError(tr("The global notes couldn't be saved: {why}").format(why=os_error(e))) from None

    def global_notes(self):
        """The global notes ({key: text}) and where they are kept: folder, file, whether that is the default folder,
        and why the file can't be read (error, None when it can)."""
        from . import notes
        folder = self.notes_folder()
        try:
            got, error = self._read_global(folder), None
        except EditorError as e:
            got, error = {}, str(e)
        return {"notes": got, "folder": str(folder), "file": str(folder / notes.FILE),
                "default": folder == SETTINGS_FILE.parent, "error": error}

    def set_global_note(self, key, text):
        """Writes the global note on one thing (notes.py's keys); "" removes it. Not part of the project or its Undo:
        the window asks before a note with words goes. Returns global_notes()."""
        from . import notes
        try:
            key, text = notes.check(key, text)
        except ValueError as e:
            raise EditorError(str(e)) from None
        with self.notes_lock:
            folder = self.notes_folder()
            got = self._read_global(folder)
            if text:
                got[key] = text
            else:
                got.pop(key, None)
            self._write_global(folder, got)
        return self.global_notes()

    def set_notes_folder(self, folder=None):
        """Keeps the global notes in another folder (None: the default one). Notes in a notes file there already come
        together with these (notes.merge, these first); the file in the old folder stays as it is."""
        from . import notes
        new = Path(folder) if given(folder) else SETTINGS_FILE.parent
        if not new.is_absolute():
            raise EditorError(tr("Choose a folder (a full path)"))
        with self.notes_lock:
            old = self.notes_folder()
            if os.path.normcase(os.path.abspath(new)) != os.path.normcase(os.path.abspath(old)):
                try:
                    mine = self._read_global(old)
                except EditorError:  # a damaged file stays behind: moving away from it is the way out
                    mine = {}
                there = self._read_global(new)
                if mine or (new / notes.FILE).exists():
                    self._write_global(new, notes.merge(mine, there))
            save_settings(notes_folder=None if new == SETTINGS_FILE.parent else str(new))
        return self.global_notes()

    def _note_name(self, key: str) -> str:
        """What a note is on, in words, for an export: the item's name, or a clip's item and ID."""
        kind, _, rest = key.partition(":")
        if self.lib:
            try:
                if kind == "item":
                    return self._list_name(rest)
                if kind == "clip":
                    home = self.lib.home(int(rest))
                    return (tr("{item}, clip {id}").format(item=self._list_name(home), id=rest) if home
                            else tr("Clip {id}").format(id=rest))
            except (KeyError, ValueError):
                pass
        return key

    def export_notes(self, path, what="global", form="md"):
        """Writes notes to a file: the global ones, the open project's or both (what), as Markdown to read or as the
        JSON that Import Notes reads (form; both sets in one, notes.merge). Returns {path, count}."""
        from . import notes
        if what not in ("global", "project", "both") or form not in ("md", "json"):
            raise EditorError("Notes are exported as global, project or both, in md or json")
        if not given(path) or not Path(path).is_absolute():
            raise EditorError(tr("Choose where to save the notes"))
        p = self.project
        if what != "global" and not p:
            raise EditorError(tr("Open a project to export the project notes"))
        sets = []
        if what != "project":
            sets.append((tr("Global Notes"), self._read_global()))
        if what != "global":  # the notes the details panel shows (older keys stay in the file, unseen)
            sets.append((tr("Project Notes: {name}").format(name=p.name),
                         {k: v for k, v in p.notes.items() if k.startswith(("clip:", "item:"))}))
        if form == "json":
            merged = {}
            for _, got in sets:
                merged = notes.merge(merged, got)
            text, count = notes.file_json(merged), len(merged)
        else:
            text, count = notes.markdown(sets, self._note_name), sum(len(got) for _, got in sets)
        try:
            write_whole(path, text)
        except OSError as e:
            raise EditorError(tr("The notes couldn't be saved: {why}").format(why=os_error(e))) from None
        return {"path": str(path), "count": count}

    def import_notes(self, path):
        """Brings the notes of a notes file (export_notes' JSON) or a project file into the global notes; a thing with
        notes on both sides keeps both texts (notes.merge). Returns global_notes() with `added`: the things that got a
        note or more words."""
        from . import notes
        if not given(path):
            raise EditorError(tr("Choose a notes file"))
        path = Path(path)
        if not path.is_file():
            raise EditorError(tr("{path} wasn't found").format(path=path))
        try:
            more = notes.read_file(path)
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=path.name, why=os_error(e))) from None
        except ValueError:
            raise EditorError(tr("{file} isn't a notes file or an Audiodiver project").format(file=path.name)) from None
        with self.notes_lock:
            folder = self.notes_folder()
            got = self._read_global(folder)
            merged = notes.merge(got, more)
            added = sum(1 for k, v in merged.items() if v != got.get(k))
            if added:
                self._write_global(folder, merged)
        return {**self.global_notes(), "added": added}

    def set_icon(self, image):
        """Uses an image file as the mod's icon. Like audio, it stays where it is and the project points at it;
        the build fits it to Arsenal's 540x540 PNG. The icon's frame stays as it is."""
        from PIL import Image
        from . import arsenal
        p = self._need_project()
        if not given(image):
            raise EditorError(tr("Choose an image"))
        image = Path(image)
        if not image.is_file():
            raise EditorError(tr("{path} wasn't found").format(path=image))
        try:
            arsenal.icon_png(image)
        except Image.DecompressionBombError:
            raise EditorError(tr("{file} is too large to use as an icon").format(file=image.name)) from None
        except (ValueError, OSError) as e:
            raise EditorError(str(e)) from None
        try:
            rel = image.resolve().relative_to(p.path.parent.resolve(), walk_up=True).as_posix()
        except ValueError:  # another drive
            rel = str(image.resolve())
        return self._edit("settings", lambda p: setattr(p, "icon", {**p.icon, "image": rel}))

    def icon(self, preview=None) -> bytes:
        """The open project's icon as the build would package it (PNG bytes). preview: an icon (as settings takes
        it) to draw instead of the saved one, for trying a border or corners before they are saved."""
        import json
        from .build import BuildError, icon_bytes
        p = self._need_project()
        icon = p.icon if preview is None else self._icon(p, preview)
        # drawn once for each image and frame: fitting a big image takes a few hundred ms, and the Project and Build
        # tabs ask again each time they show
        try:
            st = p.file(icon["image"]).stat() if icon.get("image") else None
        except (OSError, ValueError, TypeError):
            st = None
        key =(str(p.path), json.dumps(icon, sort_keys=True), st and (st.st_mtime_ns, st.st_size))
        if (got := self._icons.get(key)) is not None:
            return got
        try:
            png = icon_bytes(p, icon)
        except BuildError as e:
            raise EditorError(str(e)) from None
        self._icons = {**dict(list(self._icons.items())[-7:]), key: png}
        return png

    @staticmethod
    def _icon_sig(p: Project) -> str:
        """Changes when the icon would look different: its settings, or its image file written again. The window
        asks for the icon again only then."""
        import json
        try:
            st = p.file(p.icon["image"]).stat() if p.icon.get("image") else None
        except (OSError, ValueError, TypeError):
            st = None
        what =[json.dumps(p.icon, sort_keys=True), st and [st.st_mtime_ns, st.st_size]]
        return f"{zlib.crc32(repr(what).encode()):08x}"

    @staticmethod
    def _segment_id(segment) -> int:
        try:
            return int(segment)
        except (TypeError, ValueError, OverflowError):
            raise EditorError(f"{segment!r} isn't a segment ID") from None

    @staticmethod
    def _cue_ms(v) -> float | None:
        """A cue point the UI sends, in ms; None for an empty one."""
        if v is None or v == "":
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise EditorError("A cue point is a number of milliseconds")
        try:
            ms = float(v)
        except ValueError:
            raise EditorError("A cue point is a number of milliseconds") from None
        if not math.isfinite(ms) or ms < 0 or ms > 3_600_000:
            raise EditorError(tr("A cue point is a number of milliseconds from 0"))
        return ms

    @staticmethod
    def _cues_ok(o: dict) -> dict:
        if "entry_marker" in o and "exit_marker" in o and o["entry_marker"] >= o["exit_marker"]:
            raise EditorError(tr("The Entry cue point comes before the Exit"))
        return o

    @staticmethod
    def _put_cues(p: Project, seg: int, o: dict):
        if o:
            p.segment_overrides[seg] = dict(o)
        else:
            p.segment_overrides.pop(seg, None)

    def segment_override(self, segment, entry_marker=None, exit_marker=None):
        """Sets (or, with neither, clears) a music segment's cue points in ms of its new audio."""
        seg = self._segment_id(segment)
        o = self._cues_ok({k: ms for k, v in (("entry_marker", entry_marker), ("exit_marker", exit_marker))
                           if (ms := self._cue_ms(v)) is not None})
        return self._edit("segment", lambda p: self._put_cues(p, seg, o))

    def segment_overrides(self, segments, **cues):
        """Cue points for several music segments at once, in ms of each one's new audio: one given (entry_marker,
        exit_marker) goes on every segment, an empty one comes off every segment, and one not given stays as each
        segment has it."""
        if not isinstance(segments, list) or not segments:
            raise EditorError(tr("Choose the segments to change"))
        if unknown := set(cues) - {"entry_marker", "exit_marker"}:
            raise EditorError(f"Not a cue point: {', '.join(sorted(unknown))}")
        segs, given = [self._segment_id(s) for s in segments], {k: self._cue_ms(v) for k, v in cues.items()}

        def apply(p):  # a segment whose Entry would come after its Exit stops the whole edit
            for seg in segs:
                o = {k: v for k, v in {**p.segment_overrides.get(seg, {}), **given}.items() if v is not None}
                self._put_cues(p, seg, self._cues_ok(o))
        return self._edit("segment", apply)

    def _segments_of(self, sid: int) -> frozenset:
        """The music segments that play a source (none without the game)."""
        if not self.catalog:
            return frozenset()
        if sid not in self._segments:
            cm = self.catalog.cm
            self._segments[sid] = frozenset(s["segment"] for c in cm.by_source.get(sid, []) for s in cm.cues[c]["segments"]
                                            if any(sl["source"] == sid for st in s["stems"] for sl in st["slots"]))
        return self._segments[sid]

    def same_cue_points(self, segment, source):
        """Gives the cue points of `segment` (none, where it has none) to every other segment that plays the file
        replacing `source`. Returns the project's state, with `segments`: how many changed."""
        self.require_game()
        seg, r, p = self._segment_id(segment), self._rep(source), self._need_project()
        if r.silence:
            raise EditorError(tr("Silence has no cue points"))
        sources = {self._target(x.target) for x in p.replacements if x.audio == r.audio and not x.silence}
        segs, changed = sorted(set().union(*(self._segments_of(sid) for sid in sources)) - {seg}), []

        def apply(proj):  # read under the edit's lock: a cue point typed just before is in
            o = dict(proj.segment_overrides.get(seg, {}))
            for s in segs:
                if proj.segment_overrides.get(s, {}) != o:
                    self._put_cues(proj, s, o)
                    changed.append(s)
        return {**self._edit("segment", apply), "segments": len(changed)}

    # --- the project's folder (projectfiles.py)
    def _history(self) -> list[dict]:
        """The open project and every step of its undo history, as to_json() dicts: what may still use a file."""
        return [self.project.to_json(), *(e[1] for e in self.undo_stack), *(e[1] for e in self.redo_stack)]

    def projects_folder(self) -> str:
        """Where new projects go: the folder the last one was made in, else Documents/Audiodiver/Projects (made when
        asked for, so the dialog can start in it)."""
        from .repatch import documents
        f = Path(load_settings().get("projects_folder") or documents() / "Audiodiver" / "Projects")
        try:
            f.mkdir(parents=True, exist_ok=True)
        except OSError:  # a drive that is gone
            f = documents()
        return str(f)

    # jobs that write no file beside a project: the rest can be halfway through writing one (an import decodes its
    # audio into audio/imported before its edit adds it to the project)
    READ_ONLY_JOBS = ("check", "combine_read")

    def _files_busy(self):
        """Refuses while a job that writes files beside a project runs."""
        if any(j.state == "running" and j.kind not in self.READ_ONLY_JOBS for j in self.jobs.values()):
            raise EditorError(tr("Wait until the running job is done"))

    def move_to_own_folder(self):
        """Gives the project a folder of its own, beside its file and named like it. The project file moves there,
        with what Audiodiver made for it (slices, imported and collected audio) and its builds in the default build
        folder. Files a person picked stay where they are, and the project points at them. A file another project in
        the old folder uses is copied there; the others are renamed into place (projectfiles.carry), so a move takes a
        moment whatever their size. The undo history moves with the project."""
        from . import projectfiles as pf
        from .arsenal import slug
        with self.lock:
            p = self._need_project()
            if pf.own_folder(p.path):
                raise EditorError(tr("The project already has a folder to itself"))
            self._files_busy()
            self.flush()  # the move plan reads the project file
            old_file, old = p.path, p.path.parent
            dest = pf.move_dest(old_file)
            plan = pf.move_plan(old_file, dest, self._history())
            if not p.build_folder:
                s = slug(p.name)
                plan |= {pf.norm(z): dest / "build" / z.name for z in (old / "build").glob(f"{s}-*.zip")
                         if z.stem[len(s) + 1:].isdigit()}
            done = []
            try:
                dest.mkdir(parents=True, exist_ok=True)  # a project with nothing to carry still gets its folder
                done = pf.carry(old_file, plan)
                moved = Project.from_json(pf.rebase(p.to_json(), old, dest, plan), dest / f"{dest.name}.audi")
                moved.save()
            except BaseException as e:
                if pf.put_back(done):  # (carry puts back what it did when it fails itself)
                    shutil.rmtree(dest, ignore_errors=True)  # made just now: nothing else is in it
                if isinstance(e, OSError):
                    raise EditorError(tr("The project couldn't move: {why}").format(why=os_error(e))) from None
                raise
            self.project, self._view = moved, None
            self.undo_stack = [(label, pf.rebase(d, old, dest, plan), at) for label, d, at in self.undo_stack]
            self.redo_stack = [(label, pf.rebase(d, old, dest, plan), at) for label, d, at in self.redo_stack]
            self.revision += 1
            try:
                old_file.unlink()
            except OSError as e:
                log.warning("the old project file stays: %s", os_error(e))
            pf.prune(old)
            log.info("project moved from %s to %s: %d files moved, %d copied", old_file, moved.path,
                     sum(m for *_, m in done), sum(not m for *_, m in done))
            return self.project_state()

    def move_project(self, folder, check=False):
        """Moves the project's folder, with everything in it, into `folder` (made when it isn't there), under the
        name it has, or "<name> 2"... when that is taken there. Paths to files outside the project's folder are
        written again, so the project finds every file as before. A project without a folder of its own gets one
        first (move_to_own_folder). On one drive the folder is renamed; to another, it is copied and the old one
        taken away ({…project, old_left} says when some of it stayed). The undo history moves with the project.
        check: only {dest, copy}, where it would go and whether it is copied there."""
        from . import projectfiles as pf
        from .game import in_game_folder
        if not isinstance(folder, str) or not folder.strip() or not Path(folder).is_absolute():
            raise EditorError(tr("Choose a folder to move the project to (a full path)"))
        to = pf.norm(folder)
        with self.lock:
            p = self._need_project()
            self._files_busy()
            self.flush()  # the folder moves with the project file in it
            if self.ix and in_game_folder(to, self.ix.game.data):
                raise EditorError(tr("That folder is inside the game folder, and Audiodiver never writes there"))
            own = pf.own_folder(p.path)
            old = p.path.parent if own else pf.move_dest(p.path)  # the folder that moves
            if pf.key(to) == pf.key(old.parent):
                raise EditorError(tr("The project is in that folder already"))
            if pf.inside(to, old) is not None:
                raise EditorError(tr("Choose a folder outside the project's folder"))
            if to.exists() and not to.is_dir():
                raise EditorError(tr("That is a file, not a folder"))
            dest = pf.free(to / old.name)
            other_drive = os.path.splitdrive(old)[0].lower() != os.path.splitdrive(dest)[0].lower()
            if check:
                return {"dest": str(dest), "copy": other_drive}
            if not own:
                self.move_to_own_folder()
                p, old = self.project, self.project.path.parent
                dest = pf.free(to / old.name)
            made = not to.exists()

            def back():  # a failed move takes away the folder it made for the project
                if other_drive:
                    shutil.rmtree(dest, ignore_errors=True)
                if made:
                    try:
                        to.rmdir()
                    except OSError:
                        pass
            try:
                to.mkdir(parents=True, exist_ok=True)
                if other_drive:
                    shutil.copytree(old, dest)
                else:
                    os.replace(old, dest)
            except OSError as e:
                back()
                raise EditorError(tr("The project couldn't move: {why}").format(why=os_error(e))) from None
            try:
                moved = Project.from_json(pf.rebase(p.to_json(), old, dest, whole=True), dest / p.path.name)
                moved.save()
            except BaseException as e:
                if not other_drive:
                    os.replace(dest, old)
                back()
                if isinstance(e, OSError):
                    raise EditorError(tr("The project couldn't move: {why}").format(why=os_error(e))) from None
                raise
            self.project, self._view = moved, None
            self.undo_stack = [(label, pf.rebase(d, old, dest, whole=True), at) for label, d, at in self.undo_stack]
            self.redo_stack = [(label, pf.rebase(d, old, dest, whole=True), at) for label, d, at in self.redo_stack]
            self.revision += 1
            left = False
            if other_drive:
                shutil.rmtree(old, ignore_errors=True)
                left = old.exists()
            log.info("project moved from %s to %s%s", old, dest, " (some of the old folder stays)" if left else "")
            return {**self.project_state(), "old_left": left}

    def unused_files(self):
        """The files in Audiodiver's folders beside the project that nothing uses (projectfiles.unused):
        {folder, files: [{path, rel, bytes}], bytes}. rel is the path in the project's folder, as Windows writes it."""
        from . import projectfiles as pf
        with self.lock:
            p = self._need_project()
            self._files_busy()
            self.flush()  # what the project uses is read from the file
            try:
                found = pf.unused(p.path, self._history())
            except pf.FilesError as e:
                raise EditorError(str(e)) from None
            folder = p.path.parent
        files = []
        for f in found:
            try:
                files.append({"path": str(f), "rel": str(pf.inside(f, folder) or f), "bytes": f.stat().st_size})
            except OSError:
                pass  # gone meanwhile
        return {"folder": str(folder), "files": files, "bytes": sum(f["bytes"] for f in files)}

    def remove_unused_files(self, paths):
        """Moves those of `paths` that nothing uses now to the Recycle Bin, then takes away Audiodiver's folders that
        are empty. {removed, left, bytes}."""
        from . import projectfiles as pf
        if not isinstance(paths, list):
            raise EditorError(tr("Name the files to remove"))
        with self.lock:
            p = self._need_project()
            self._files_busy()
            self.flush()
            try:
                now = {pf.key(f): f for f in pf.unused(p.path, self._history())}
            except pf.FilesError as e:
                raise EditorError(str(e)) from None
            chosen = [now[k] for x in paths if isinstance(x, str) and (k := pf.key(x)) in now]
            sizes = {f: f.stat().st_size for f in chosen if f.exists()}
            left = pf.recycle(chosen)
            pf.prune(p.path.parent)
        log.info("unused files: %d to the Recycle Bin, %d left", len(chosen) - len(left), len(left))
        return {"removed": len(chosen) - len(left), "left": len(left),
                "bytes": sum(n for f, n in sizes.items() if f not in left)}

    def collect_files(self):
        """Copies the files the project uses from outside its folder into its audio/added folder and points the
        project at the copies. One step of Undo; the copies stay on disk. {…project, collected}."""
        from . import projectfiles as pf
        with self.lock:
            p = self._need_project()
            folder = p.path.parent
            plan = pf.collect_plan(folder, pf.uses(p.to_json(), folder))
            if not plan:
                return {**self.project_state(), "collected": 0}
            try:
                pf.copy(plan)
            except OSError as e:
                raise EditorError(tr("The files couldn't be copied: {why}").format(why=os_error(e))) from None

            def apply(proj: Project):
                d = pf.rebase(proj.to_json(), folder, folder, plan)
                for r, now in zip(proj.replacements, d["replacements"]):
                    r.audio = now["audio"]
                    for b, was in zip(r.blocks, now.get("blocks") or []):
                        b.audio = was.get("audio", "")
                proj.icon = d["icon"]
            return {**self._edit("collect", apply), "collected": len(plan)}

    def export_pack(self, dest):
        """Packs the project and the files it uses into dest (.audipack), as a job (projectfiles.pack)."""
        from . import projectfiles as pf
        p = self._need_project()
        if not given(dest) or not Path(dest).is_absolute():
            raise EditorError(tr("Choose where to save the pack (a full path)"))
        dest = Path(dest)
        if dest.suffix.lower() != pf.PACK:
            dest = dest.with_name(dest.name + pf.PACK)
        if not dest.parent.is_dir():
            raise EditorError(tr("{folder} is not a folder").format(folder=dest.parent))
        with self.lock:
            self.flush()  # the pack holds the project file as saved
            d, folder, name = p.to_json(), p.path.parent, p.path.stem

        def run(job):
            got = pf.pack(d, folder, name, dest, job)
            packed = ntr("{n} file packed into {pack}", "{n} files packed into {pack}", got["files"]).format(
                n=got["files"], pack=dest.name)
            if got["missing"]:  # the whole line, so a translation can order the two parts as the language needs
                packed = ntr("{packed}; {n} the project uses wasn't found",
                             "{packed}; {n} the project uses weren't found", got["missing"]).format(packed=packed,
                                                                                                   n=got["missing"])
            job.say(packed)
            return {"pack": str(dest), "mb": round(got["bytes"] / 1e6, 1), **got}
        return self._start("pack", run, p.name)

    def open_pack(self, path, folder=None):
        """Unpacks a .audipack into a folder of its own in `folder` (by default, where new projects go), as a job. Its
        result names the project file, and the window opens it."""
        from . import projectfiles as pf
        if not given(path) or not Path(path).is_file():
            raise EditorError(tr("{path} wasn't found").format(path=path))
        src = Path(path)
        into = Path(folder) if given(folder) else Path(self.projects_folder())
        if not into.is_absolute():
            raise EditorError(tr("Choose where to unpack it (a full path)"))

        def run(job):
            try:
                audi = pf.unpack(src, into, job)
            except pf.FilesError as e:
                raise EditorError(str(e)) from None
            job.say(tr("unpacked into {folder}").format(folder=audi.parent))
            return {"project": str(audi), "folder": str(audi.parent)}
        return self._start("unpack", run, src.stem)

    # --- jobs
    def _start(self, kind, fn, title="") -> dict:
        job = Job(kind, title)
        self.jobs[job.id] = job
        log.info("job %s %s started: %s", job.id, kind, title)

        def run():
            try:
                job.result = fn(job)
                job.state = "done"
                log.info("job %s done in %.1fs: %s", job.id, time.time() - job.started, job.result)
            except Cancelled:
                job.error, job.state = "cancelled", "cancelled"
                log.info("job %s cancelled after %.1fs", job.id, time.time() - job.started)
            except Exception as e:
                from .game import GameFileUnreadable
                ix = self.ix
                moved = callable(changed := getattr(getattr(ix, "game", None), "changed", None)) and changed()  # Steam updated the game under the job
                job.error = (tr(self.UPDATED) if moved
                             else tr(self.UNREADABLE) if isinstance(e, GameFileUnreadable) else plain(e))
                job.state = "failed"
                job.say(tr("failed: {why}").format(why=job.error))  # the traceback is in the log file, not the Build tab
                log.exception("job %s (%s: %s) failed", job.id, kind, title)
                if moved:
                    self._game_updated(now=True)
            job.ended = time.time()
            if self.ix and not any(j.state == "running" for j in self.jobs.values()):
                self.ix.game.trim_caches()  # the streams a job read, and packages the Library opened
        threading.Thread(target=run, daemon=True).start()
        return job.to_json()

    def cancel_job(self, job_id):
        """Asks a running job to stop; it does at its next step."""
        if job_id not in self.jobs:
            raise EditorError(tr("No job {id}").format(id=job_id))
        self.jobs[job_id].cancel_requested = True
        return self.jobs[job_id].to_json()

    def job(self, job_id):
        if job_id not in self.jobs:
            raise EditorError(tr("No job {id}").format(id=job_id))
        return self.jobs[job_id].to_json()

    # --- Mod Options (options.py): choices players make in the mod manager
    def _item_name(self, iid) -> str:
        try:
            return self._lookup(iid)["full"]
        except (KeyError, TypeError, AttributeError):
            return str(iid)

    def _options_state(self, real: Project) -> dict:
        """What project_state says of the options for players: the groups with their options, the Audio tab's picks
        and where new slots go, and every slot a group has ({source: {group, option, on, base}}; option: the
        picked option's id when it changes the slot, on: the group is picked, base: the base mod's new audio there)."""
        from .options import LETTERS
        # codes follow the order: the group's place as a letter, the option's as a number (options.code)
        groups = [{"id": g.id, "letter": LETTERS[i], "name": g.name, "description": g.description, "image": g.image,
                   "options": [{"id": o.id, "number": k + 1, "name": o.name, "description": o.description, "image": o.image,
                                "gain_db": o.gain_db, "slots": len(o.slots), "cues": len(o.cues)} for k, o in enumerate(g.options)]}
                  for i, g in enumerate(real.groups)]
        base = {self._target(r.target): r for r in real.replacements}
        slots = {}
        for g in real.groups:
            pick = g.option(self.picks.get(g.id))
            for o in g.options:
                for t in o.slots:
                    sid = self._target(t)
                    entry = slots.setdefault(str(sid), {"group": g.id, "option": None, "on": pick is not None, "base": None})
                    if o is pick:
                        entry["option"] = o.id
                    if (m := base.get(sid)) is not None:
                        entry["base"] = {"name": tr("Silence") if m.silence else Path(m.audio).name, "gain_db": m.gain_db}
        return {"groups": groups, "picks": dict(self.picks), "target": self.target, "option_slots": slots}

    def _picks_off(self):
        """The Audio tab back on the base mod: every group off."""
        from .options import BASE
        self.picks, self.target, self._view = {}, BASE, None

    def _retarget(self, p: Project):
        """Keeps the pick to a group and option the project has (an undo can take them away); new slots go to the
        group picked, or the base mod."""
        from .options import BASE
        self.picks = {g.id: self.picks[g.id] for g in p.groups if g.option(self.picks.get(g.id)) is not None}
        self.target = next(iter(self.picks), BASE)

    def _option_edit(self, fn):
        """An edit of the groups and options themselves: fn(project, options module)."""
        from . import options
        try:
            return self._edit("options", lambda p: fn(p, options))
        except options.OptionError as e:
            raise EditorError(str(e)) from None

    def _group(self, p: Project, gid):
        g = next((x for x in p.groups if x.id == gid), None)
        if g is None:
            raise EditorError(tr("That group isn't in the project any more"))
        return g

    def _option(self, p: Project, gid, oid):
        g = self._group(p, gid)
        o = g.option(oid)
        if o is None:
            raise EditorError(tr("That option isn't in the project any more"))
        return g, o

    @staticmethod
    def _option_text(v, what: str, limit: int, empty_ok=False) -> str:
        from .options import NAME_MAX
        if not isinstance(v, str) or (not empty_ok and not v.strip()):
            raise EditorError(tr("{what} needs a name").format(what=what))
        v = v.strip() if limit == NAME_MAX else v
        if len(v) > limit or any(ord(ch) < 32 for ch in v if limit == NAME_MAX):
            raise EditorError(tr("Keep it to {n} characters on one line").format(n=limit))
        return v

    def _option_image(self, p: Project, image) -> str:
        """An image for a group or an option, as the project stores it ("" for none). Like the icon, it stays where
        it is and the build fits it to a 540x540 PNG."""
        from PIL import Image
        from . import arsenal
        if not given(image):
            return ""
        image = Path(image)
        if not image.is_file():
            raise EditorError(tr("{path} wasn't found").format(path=image))
        try:
            arsenal.icon_png(image)
        except Image.DecompressionBombError:
            raise EditorError(tr("{file} is too large to use as an image").format(file=image.name)) from None
        except (ValueError, OSError) as e:
            raise EditorError(str(e)) from None
        try:
            return image.resolve().relative_to(p.path.parent.resolve(), walk_up=True).as_posix()
        except ValueError:  # another drive
            return str(image.resolve())

    def group_add(self, name=None):
        """A new group at the end, with one option to fill. The answer's `added` is its id."""
        from .options import MAX_GROUPS, NAME_MAX, Group, Option, slug
        made = []

        def apply(p, _opts):
            if len(p.groups) >= MAX_GROUPS:
                raise EditorError(tr("A mod can have up to {n} groups").format(n=MAX_GROUPS))
            text = self._option_text(name, tr("A group"), NAME_MAX) if name is not None else tr("Group {n}").format(n=len(p.groups) + 1)
            g = Group(slug(text, {x.id for x in p.groups}, "group"), text)
            g.options.append(Option("option_1", tr("Option 1")))
            p.groups.append(g)
            made.append(g.id)
        return {**self._option_edit(apply), "added": made[0] if made else None}

    def group_set(self, group, name=None, description=None, image=None):
        """Renames a group, or changes its description (what players read about it) or image ("" for none)."""
        from .options import DESCRIPTION_MAX, NAME_MAX

        def apply(p, _opts):
            g = self._group(p, group)
            if name is not None:
                g.name = self._option_text(name, tr("A group"), NAME_MAX)
            if description is not None:
                g.description = self._option_text(description, "", DESCRIPTION_MAX, empty_ok=True)
            if image is not None:
                g.image = self._option_image(p, image)
        return self._option_edit(apply)

    def group_remove(self, group):
        """Removes a group with its options. Its slots go back to the base mod's."""
        def apply(p, _opts):
            p.groups.remove(self._group(p, group))
        return self._option_edit(apply)

    def group_move(self, group, to):
        """Moves a group to place `to` (from 0): the order players see."""
        if isinstance(to, bool) or not isinstance(to, int):
            raise EditorError("A place is a whole number")

        def apply(p, _opts):
            g = self._group(p, group)
            p.groups.remove(g)
            p.groups.insert(max(0, min(len(p.groups), to)), g)
        return self._option_edit(apply)

    def option_add(self, group, name=None):
        """A new option at the end of a group, empty until the Audio tab fills it. The answer's `added` is its id."""
        from .options import MAX_OPTIONS, NAME_MAX, OFF, Option, slug
        made = []

        def apply(p, _opts):
            g = self._group(p, group)
            if len(g.options) >= MAX_OPTIONS:
                raise EditorError(tr("A group can have up to {n} options").format(n=MAX_OPTIONS))
            text = self._option_text(name, tr("An option"), NAME_MAX) if name is not None else tr("Option {n}").format(n=len(g.options) + 1)
            o = Option(slug(text, {x.id for x in g.options} | {OFF}, "option"), text)
            g.options.append(o)
            made.append(o.id)
        return {**self._option_edit(apply), "added": made[0] if made else None}

    def option_set(self, group, option, name=None, description=None, image=None, gain_db=None):
        """Renames an option, or changes its description, image ("" for none) or gain (dB added to every slot the
        base mod changes, −12 to +12)."""
        from .options import DESCRIPTION_MAX, GAIN_RANGE, NAME_MAX
        if gain_db is not None and (isinstance(gain_db, bool) or not isinstance(gain_db, (int, float))
                                    or not GAIN_RANGE[0] <= gain_db <= GAIN_RANGE[1]):
            raise EditorError(tr("An option's gain is from −12 to +12 dB"))

        def apply(p, _opts):
            _, o = self._option(p, group, option)
            if name is not None:
                o.name = self._option_text(name, tr("An option"), NAME_MAX)
            if description is not None:
                o.description = self._option_text(description, "", DESCRIPTION_MAX, empty_ok=True)
            if image is not None:
                o.image = self._option_image(p, image)
            if gain_db is not None:
                o.gain_db = round(float(gain_db), 2)
        return self._option_edit(apply)

    def option_remove(self, group, option):
        """Removes an option and what it changes. The last option of a group goes with the group."""
        def apply(p, _opts):
            g, o = self._option(p, group, option)
            g.options.remove(o)
            if not g.options:
                p.groups.remove(g)
        return self._option_edit(apply)

    def option_move(self, group, option, to):
        """Moves an option to place `to` (from 0) in the group: the first is what a mod manager picks at first."""
        if isinstance(to, bool) or not isinstance(to, int):
            raise EditorError("A place is a whole number")

        def apply(p, _opts):
            g, o = self._option(p, group, option)
            g.options.remove(o)
            g.options.insert(max(0, min(len(g.options), to)), o)
        return self._option_edit(apply)

    def option_pick(self, group=None, option=None):
        """What the Audio tab edits: one option of one group, or the base mod (none)."""
        with self.lock:
            p = self._need_project()
            if group is None or option is None:
                self.picks = {}
            else:
                g, o = self._option(p, group, option)
                self.picks = {g.id: o.id}
            self._retarget(p)
            self._view = None
            self.revision += 1
            return self.project_state()

    def option_slots_off(self, sources):
        """Takes slots out of the option picked in their group: they play as the base mod has them there. A slot no
        option of its group changes any more is the base mod's again."""
        if not isinstance(sources, list):
            raise EditorError(tr("Choose the slots to change"))
        sids = {self._source(s) for s in sources}

        def apply(p, _opts):
            for g in p.groups:
                o = g.option(self.picks.get(g.id))
                if o is not None:
                    for t in [t for t in o.slots if self._target(t) in sids]:
                        del o.slots[t]
        return self._option_edit(apply)

    def _slot_place(self, p: Project, sid: int, views: dict) -> dict:
        """Where a slot is, to name it and go to it: {item, cue, source} of a place the project lists if it has one,
        with the slot as the Library shows it ("label", _slot_label) and the item's name where that doesn't say it
        already ("name", else ""). views: the cues read so far, kept for the next slot."""
        try:  # a Helldivers 1 slot is its clip with the language over bit 64 (hd1.source)
            places = [*(self.lib.places(sid) if self.lib and not self._hd1p(p) else ()),
                      *(self.hd1.places(sid & (1 << 64) - 1) if self.hd1 and self._hd1p(p) else ())]
        except (KeyError, ValueError, AttributeError):
            places = []
        places = [x for x in places if x.get("item")]
        at = next((x for x in places if x["item"] in (p.library or [])), places[0] if places else None)
        name = ""
        if at:
            try:
                name = self._lookup(at["item"])["full"]
            except (KeyError, TypeError):
                name = ""
        if self._hd1p(p):  # a Helldivers 1 slot goes by its item
            return {"item": at["item"] if at else None, "cue": at["cue"] if at else None, "source": str(sid), "name": "",
                    "label": name or tr("Sound {id}").format(id=sid)}
        label = self._slot_label(sid, views) if self.lib and self.catalog is not None else tr("Sound {id}").format(id=sid)
        # a segment of several stems: which one, as the Audio tab says it (two stems can have one label)
        stem = next((i + 1 for v in views.values() for seg in (v or {}).get("segments_detail", []) if len(seg["stems"]) > 1
                     for i, st in enumerate(seg["stems"]) if any(sl["source"] == str(sid) for sl in st["slots"])), None)
        if stem:
            label = f"{label} · {tr('Stem {n}').format(n=stem)}"
        return {"item": at["item"] if at else None, "cue": at["cue"] if at else None, "source": str(sid),
                "name": "" if name and name in label else name, "label": label}

    def option_changes(self, group, option):
        """What an option changes from the base mod (options.changes), each slot with where it is (_slot_place) and
        each segment with its id: {"slots": [...], "segments": [...], "gain_db"}."""
        from . import options
        with self.lock:
            p = self._need_project()
            g, o = self._option(p, group, option)
            slots, segments, views = [], [], {}
            for row in options.changes(p, g, o, self._target):
                if "slot" in row:
                    sid = self._target(row["slot"])
                    slots.append({**self._slot_place(p, sid, views), "fields": row["fields"]})
                else:
                    segments.append({"segment": str(row["segment"]), "fields": row["fields"]})
            slots.sort(key=lambda s: (s["label"].lower(), s["source"]))
            return {"slots": slots, "segments": segments, "gain_db": o.gain_db}

    def option_revert(self, group, option, slots=(), segments=()):
        """Takes changes out of an option: slots (sources) and segments' cue points play as the base mod has them
        there. A slot no option of the group changes any more is the base mod's again."""
        if not isinstance(slots, (list, tuple)) or not isinstance(segments, (list, tuple)):
            raise EditorError(tr("Choose the changes to undo"))
        sids = {self._source(s) for s in slots}
        try:
            segs = {int(x) for x in segments}
        except (TypeError, ValueError):
            raise EditorError(tr("Choose the changes to undo")) from None

        def apply(p, _opts):
            _, o = self._option(p, group, option)
            for t in [t for t in o.slots if self._target(t) in sids]:
                del o.slots[t]
            for seg in segs:
                o.cues.pop(seg, None)
        return self._option_edit(apply)

    def option_image(self, group, option=None) -> bytes:
        """A group's or option's image as the build packages it (a 540x540 PNG)."""
        from . import arsenal
        p = self._need_project()
        g = self._group(p, group)
        x = g if option is None else self._option(p, group, option)[1]
        if not x.image:
            raise EditorError(tr("No image"))
        try:
            return arsenal.icon_png(p.file(x.image))
        except (ValueError, OSError) as e:
            raise EditorError(str(e)) from None

    def _sound_banks(self, p: Project, sids, listed: set) -> set[int]:
        banks = set()
        for sid in sids:
            every = self.ix.banks_for(sid)
            banks |= (every & listed) or every
        return banks

    def _group_reach(self, p: Project, listed: set) -> dict:
        """{group id: (banks, {option id: (banks, streams)})}, near enough to show what each option costs before a
        build: the banks of each slot an option changes (as build.reach keeps a sound to the project's banks), the
        base mod's banks for an option with a gain, and the streams of the slots it gives other audio."""
        from .options import owned
        mine = set(owned(p.groups, self._target))
        base = {self._target(r.target) for r in p.replacements} | {self._target(t) for t in p.gains}
        out = {}
        for g in p.groups:
            every, per = set(), {}
            for o in g.options:
                banks = self._sound_banks(p, {self._target(t) for t in o.slots}, listed)
                if o.gain_db:
                    banks |= self._sound_banks(p, base - mine, listed)
                streams = set()
                for t, patch in o.slots.items():
                    if (patch is None or "audio" in patch or patch.get("new_audio") is False) and \
                            (fid := self.ix.stream_file(self._target(t))) is not None:
                        streams.add(fid)
                per[o.id] = (banks, streams)
                every |= banks
            out[g.id] = (every, per)
        return out

    def _shared_banks(self, p: Project, reach: dict | None = None) -> list[dict]:
        """Pairs of groups whose options change the same banks: [{a, b, banks}]. In Helldivers 2 mod managers the
        later one wins there, whatever players pick."""
        if self._hd1p(p) or not self.ix:
            return []
        reach = reach or self._group_reach(p, self._listed_banks(p) if not p.every_bank else set())
        return [{"a": a.id, "b": b.id, "banks": len(reach[a.id][0] & reach[b.id][0])}
                for i, a in enumerate(p.groups) for b in p.groups[i + 1:] if reach[a.id][0] & reach[b.id][0]]

    def options_plan(self):
        """What each option costs and which groups change the same banks, before a build: {options: {"<group>/
        <option>": {banks, mb}}, shared: [{a, b, banks}]}. Sizes are the game's banks and streams the option
        replaces (about what its part of the ZIP holds)."""
        from .game import WWISE_BANK, WWISE_STREAM
        self.require_game()
        p = self._need_project()
        if self._hd1p(p):
            return {"options": {}, "shared": []}
        reach = self._group_reach(p, self._listed_banks(p) if not p.every_bank else set())

        def size(fid, tid, archives):
            at = self.ix.game.contents(archives[0]).get((fid, tid)) if archives else None
            return (at[1] + at[3]) if at else 0
        out = {}
        for g in p.groups:
            for oid, (banks, streams) in reach[g.id][1].items():
                mb = (sum(size(b, WWISE_BANK, self.ix.banks.get(b, {}).get("archives")) for b in banks)
                      + sum(size(s, WWISE_STREAM, self.ix.streams.get(s)) for s in streams)) / 1e6
                out[f"{g.id}/{oid}"] = {"banks": len(banks), "mb": round(mb, 1)}
        return {"options": out, "shared": self._shared_banks(p, reach)}

    def _option_build(self, snapshot: Project):
        """The options a build makes beside the base mod: for Helldivers 2, [(Group, [(Option, the project with it
        picked)])]; for Helldivers 1, hd1_build.OptionBuild."""
        live = [g for g in snapshot.groups if g.options]
        if not live:
            return None
        if self._hd1p(snapshot):
            return hd1_build.OptionBuild(live, lambda picks: self._resolve(picks, snapshot))
        return [(g, [(o, self._resolve({g.id: o.id}, snapshot)) for o in g.options]) for g in live]

    def build(self, bump=True):
        from .build import BuildError, build
        self.require_game()
        p = self._need_project()
        self.flush()  # the build reads the project file

        def run(job):
            with self.lock:
                snapshot = Project.load(p.path) if p.path.exists() else p
                made_from = build_inputs(snapshot)

            def progress(doing, done=None, total=None):  # and a cancel stops the build here
                if total:
                    job.total = total
                job.step(doing, done)
            if self._hd1p(snapshot):
                if not self.hd1:
                    raise EditorError(tr("Helldivers 1 wasn't found. Choose the game folder in Settings ▸ System."))
                try:
                    self.hd1.categories(i18n.language())
                    zip_path = hd1_build.build(snapshot, self.hd1, log=job.say, step=progress, choices=self._option_build(snapshot))
                except hd1_build.Hd1BuildError as e:
                    raise EditorError(str(e)) from None
                if wrong := hd1_build.verify(zip_path, self.hd1):
                    raise EditorError(tr("The build failed the check after building: {why}").format(why=wrong[0]))
                built_for = ""
            else:
                try:
                    zip_path = build(snapshot, self.ix, log=job.say, step=progress, listed=self._listed_banks(snapshot),
                                     choices=self._option_build(snapshot))
                except BuildError as e:
                    raise EditorError(str(e)) from None
                built_for = self.ix.game.version
            # zip: what the build made, the ZIP or, without one, the folder of patch files
            result = {"zip": str(zip_path), "folder": str(zip_path.parent), "version": snapshot.version,
                      "mb": round(_size(zip_path) / 1e6, 1), "game": snapshot.game, "is_zip": zip_path.is_file()}
            self._bump_version(snapshot.path, snapshot.version + 1 if bump else 0, built_for, made_from)
            return result
        with self.build_lock:  # two builds sent together both started, and wrote one .partial ZIP
            if any(j.kind == "build" and j.state == "running" for j in self.jobs.values()):
                raise EditorError(tr("A build is already running"))
            if not self._hd1p(p) and not (p.zip_mod or p.patch_files):
                from .build import no_output
                raise EditorError(no_output())
            if not self._has_work(p):
                raise EditorError(tr("Nothing to build yet. Replace some audio, set a piece in the Soundtrack or "
                                     "change a line of text first."))
            if problems := self.project_state()["problems"]:
                if len(problems) == 1:
                    raise EditorError(tr("Fix the problems on the Build tab first: {problem}").format(
                        problem=problems[0]))
                raise EditorError(ntr("Fix the problems on the Build tab first: {problem} (and {n} more)",
                                      "Fix the problems on the Build tab first: {problem} (and {n} more)",
                                      len(problems) - 1).format(problem=problems[0], n=len(problems) - 1))
            return self._start("build", run)

    def _bump_version(self, path, version, built_for="", built_from=""):
        """After a build, its project goes on to the next version (0: stays) and notes the game version it was made
        on and what it was made from: the project that was built, even if another is open by now (or none). Not an
        edit: undo and redo keep it (version_floor, built_for, built_from), so the next build never overwrites the
        ZIP just made."""
        with self.lock:
            p = self.project if self.project and self.project.path == path else None
            if p is None:
                try:
                    p = Project.load(path)
                except (OSError, ValueError, KeyError):
                    return  # moved or deleted meanwhile: nothing to move on
            self.version_floor[p.guid] = max(version, self.version_floor.get(p.guid, 0))
            if built_for:
                self.built_for[p.guid] = built_for
            if built_from:
                self.built_from[p.guid] = built_from
            if p.version < version or (built_for and p.built_for != built_for) or (built_from and p.built_from != built_from):
                p.version = max(p.version, version)
                p.built_for = built_for or p.built_for
                p.built_from = built_from or p.built_from
                p.save()
                if p is self.project:  # written whole: what waited is in the file too
                    self.unsaved_since = None
                self.revision += 1

    def import_patch(self, patch_path, mode="add"):
        """Turns an existing .patch_0 (any mod, old tool or Audiodiver) into assignments: every replaced source's
        audio is decoded to <project>/audio/imported/<archive>-<digest>/<source>.wav, and every line of the game text
        its string tables change becomes a text edit (a patch of text alone comes in too). mode "add": it joins what
        the project has (where both have audio for a slot, the patch's goes in); "replace": the project's audio goes
        first (its new audio, additions, cue points, settings and list; its text edits stay). One edit either way,
        so Undo takes it back. The job's result is import_mod's."""
        self.require_game()
        p = self._need_project()
        if mode not in ("add", "replace"):
            raise EditorError("An import adds to the project or replaces the audio in it")
        if not given(patch_path):
            raise EditorError(tr("Choose a mod's .patch_0 file"))
        patch_path = Path(patch_path)
        if not patch_path.is_file():
            raise EditorError(tr("{path} wasn't found").format(path=patch_path))
        if not re.search(r"\.patch_\d+$", patch_path.name, re.I):
            raise EditorError(tr("{file} isn't a patch file. Choose a .patch_0 file. Audiodiver also reads the .stream "
                                 "file next to it.").format(file=patch_path.name))

        def run(job):
            read = self._import_read(job, [patch_path], p.path.parent)
            self._something_in(read.reads, read.lines, read.lines, read.failed, patch_path.name)
            if not self.project or self.project.path != p.path:
                raise EditorError(tr("Another project was opened during the import. Open this project again and import "
                                     "again."))
            count = {}

            def apply(proj):  # what the patch replaces joins the project's list (_cover), so the Editor shows it
                if mode == "replace":
                    self._without_audio(proj)
                count["added"] = self._put_import(proj, read, read.lines)
            self._edit("import", apply)
            return self._import_result(read, count["added"], read.lines, p.path,
                                       read.dirs[0] if read.dirs else p.path.parent)
        return self._start("import", run)

    @staticmethod
    def _without_audio(p: Project):
        """An import's "replace": the project's audio goes first (new audio, additions, cue points, settings and the
        list). The files stay on disk, and so do the project's text edits."""
        p.replacements, p.additions, p.settings, p.segment_overrides = [], [], {}, {}
        p.curves, p.curves_off, p.filters, p.radio_off, p.radio_quieter = {}, set(), {}, set(), False
        p.library, p.imported_banks = [], []

    def _other_changes(self, other: dict) -> str:
        """The line that says what a mod's patch changes in its banks and can't come in ({bank: how many}, Found.other):
        the first banks by name, and how many more."""
        names = [self.lib.bank_label(b) if self.lib and b in self.ix.banks else str(b) for b in other]
        total = sum(other.values())
        changes = ntr("{n} other change", "{n} other changes", total).format(n=total)
        if len(names) == 1:
            return tr('{changes} in "{bank}": settings such as effects, positioning or how a container picks sounds').format(
                changes=changes, bank=names[0])
        shown = ", ".join(names[:OTHER_BANKS_NAMED])
        if len(names) > OTHER_BANKS_NAMED:
            more = len(names) - OTHER_BANKS_NAMED
            shown = ntr("{names} and {n} more", "{names} and {n} more", more).format(names=shown, n=more)
        return tr("{changes} in {n} banks ({names}): settings such as effects, positioning or how a container picks "
                  "sounds").format(changes=changes, n=len(names), names=shown)

    def _patch_audio(self, patch_path: Path, out_dir: Path, job, reuse=False):
        """What a mod's patch replaces, adds and sets (addition.from_patch), its audio decoded into out_dir as WAVs, each
        keeping the patch's own encoding for builds (build.keep_encoding). Returns (got, replaced, files, skipped):
        replaced {the game's source: wem}, files {source or new clip: wav}, skipped: how many couldn't be decoded.
        reuse: out_dir is this patch's alone (Combine's cache), and the WAVs a finished reading left there (it writes
        `.done`) are used again, not decoded again."""
        import struct
        from .addition import cue_points, from_patch, same_audio
        from .build import keep_encoding
        from .patch import diff
        job.say(tr("reading {file}").format(file=patch_path.name))
        try:
            d = diff(str(patch_path), self.ix)
            got = from_patch(self.ix, d)  # what it adds (Unwise's new takes, layers, rewired sounds) and replaces
        except (AssertionError, struct.error, ValueError, KeyError, IndexError):
            raise EditorError(tr("{file} can't be read as a game patch").format(file=patch_path.name)) from None
        # the changes in each bank that can't come in (addition.Found.other), with the bank as the Library names it
        if got.other:  # one line however many banks: a mod that touches every weapon has dozens
            got.left.append(self._other_changes(got.other))
        replaced, gone = {}, 0  # the game's source id -> wem bytes; streams this game version doesn't have
        for fid, data in d["streams"].items():
            try:
                sid = self.ix.resolve(fid)
            except KeyError:
                job.say(tr("stream {id} is not in this game version; skipped").format(id=fid))
                gone += 1
                continue
            try:
                if same_audio(data, self.ix.wem(sid)):  # the game's clip in an older file: not the mod's audio
                    got.older.add(sid)
                    continue
            except KeyError:
                pass
            replaced[sid] = data
        for sid, data in got.replaced.items():
            replaced.setdefault(sid, data)
        got.cues = cue_points(d, replaced)
        new = {src: data for *_, src, data in got.takes} | {src: data for _, src, data in got.own}
        for line in got.left:
            job.say(tr("left out: {what}").format(what=line))
        if got.stale:
            job.say(ntr("{n} sound of an older game version, which the game no longer has, left out",
                        "{n} sounds of an older game version, which the game no longer has, left out",
                        len(got.stale)).format(n=len(got.stale)))
        if got.older:
            job.say(ntr("{n} object as an older game version had it; the current one is used",
                        "{n} objects as an older game version had them; the current ones are used",
                        len(got.older)).format(n=len(got.older)))
        if got.merged:
            job.say(ntr("{n} object copied from another bank by the tool that made the mod; each bank's own is used",
                        "{n} objects copied from another bank by the tool that made the mod; each bank's own are used",
                        len(got.merged)).format(n=len(got.merged)))
        if curves := len(got.curves) + len(got.curves_off):
            job.say(ntr("{n} volume curve from the mod", "{n} volume curves from the mod", curves).format(n=curves))
        if got.radio:
            job.say(ntr("radio filter off for {n} voice, from the mod", "radio filter off for {n} voices, from the mod",
                        len(got.radio.off)).format(n=len(got.radio.off)))
        found = {**new, **replaced}
        if not found and (got.settings or got.curves or got.curves_off or got.radio):
            return got, replaced, {}, 0  # only settings
        if not found and (gone or got.stale) and not got.left:  # e.g. the flag anthem, gone from the game in 7.2.2
            raise EditorError(tr("{file} only changes audio that this game version no longer has. The game removed it "
                                 "in an update, so there is nothing to bring in.").format(file=patch_path.name) + " "
                              + tr("Open the mod in Tools ▸ Patch Content to replace that audio inside the mod."))
        if not found:
            raise EditorError(tr("{file} replaces, adds or sets nothing Audiodiver can bring in ({why})").format(
                file=patch_path.name, why=got.left[0]) if got.left
                else tr("{file} replaces, adds or sets nothing").format(file=patch_path.name))
        out_dir.mkdir(parents=True, exist_ok=True)
        files, job.total = {}, len(found)
        decoded = reuse and (out_dir / ".done").is_file()
        for i, (sid, data) in enumerate(sorted(found.items()), 1):
            wem_path, wav = out_dir / f"{sid}.wem", out_dir / f"{sid}.wav"
            if decoded and wav.is_file():
                keep_encoding(wav, data)
                files[sid] = wav
                job.step(tr("Decoding {n} of {total}").format(n=i, total=len(found)), i)
                continue
            wem_path.write_bytes(data)
            try:
                subprocess.run([wem.VGMSTREAM, "-o", str(wav), str(wem_path)], check=True, capture_output=True)
                keep_encoding(wav, data)
                files[sid] = wav
            except subprocess.CalledProcessError:
                job.say(tr("source {id}: can't decode the audio; skipped").format(id=sid))
            finally:
                wem_path.unlink(missing_ok=True)
            job.step(tr("Decoding {n} of {total}").format(n=i, total=len(found)), i)
        if not files:
            what = (tr("The sound in {file} couldn't be decoded.") if len(found) == 1 else
                    ntr("None of the {n} sounds in {file} could be decoded.",
                        "None of the {n} sounds in {file} could be decoded.", len(found)))
            hint = (tr("The folder {folder} has too long a path for the decoder. Choose a shorter one.")
                    if len(str(out_dir)) > 230 else tr("Is the .stream file next to the patch?"))
            raise EditorError(what.format(file=patch_path.name, n=len(found)) + " " + hint.format(folder=out_dir))
        if reuse:
            (out_dir / ".done").write_text("")
        return got, replaced, files, len(found) - len(files)

    def _fill_from_patch(self, p: Project, got, replaced: dict, files: dict) -> int:
        """Puts a patch's audio (_patch_audio) into a project: what it replaces, then what it adds, its settings on
        the game's objects and its cue points (a later import's go over an earlier one's). Make-Up Gain on Sounds,
        MusicTracks and the containers above Sounds goes on the slots of the clips they play (addition.Found.gains):
        the new audio's where the slot has some, else the Original's. Returns how many slots it added or changed."""
        from .addition import MAKEUP_GAIN
        for sid, wav in files.items():
            if sid in replaced:
                self._set(p, sid, str(wav), label=tr("imported {id}").format(id=sid))
        for seg, (cues, clips) in got.cues.items():  # a segment the patch gives new audio takes its cue points too
            if clips & files.keys():
                self._put_cues(p, seg, cues)
        for oid, changes in got.settings.items():
            moved = oid in got.moved  # the gain is the slots' now, not a setting beside them
            kept = {k: v for k, v in {**p.settings.get(oid, {}), **changes}.items() if not (moved and k == MAKEUP_GAIN)}
            if kept:
                p.settings[oid] = kept
            else:
                p.settings.pop(oid, None)
        p.imported_banks = sorted(set(p.imported_banks) | got.banks)  # where its sounds go (build.reach)
        p.curves_off |= got.curves_off
        p.curves.update(got.curves)
        p.radio_off |= got.radio.off
        p.radio_quieter |= got.radio.quieter
        added = self._take_in(p, got, files)
        own = {a.sound: a.source for a in p.additions if a.kind == "own"}  # its clip may have a new ID (_take_in)
        gains = {}  # of two objects that play one clip, the higher gain, as a build gives the clip
        for oid, (clips, db) in got.gains.items():
            for c in [own[oid]] if oid in own else clips:
                gains[c] = max(gains.get(c, db), db)
        current = {self._target(r.target): r for r in p.replacements}
        for c, db in gains.items():
            db = max(GAIN_DB[0], min(GAIN_DB[1], round(db, 2)))
            sid = self._target(c)
            if (r := current.get(sid)) and not r.silence:
                r.gain_db = db
                continue
            if sid in p.added() or not self.ix.banks_for(sid):
                continue  # no Original to set
            for t in [t for t in p.gains if self._target(t) == sid]:
                del p.gains[t]
            if db:
                p.gains[sid] = db
        return added

    # --- importing a mod (Import Mod): a ZIP, a folder or a patch, with the options chosen in it, into a new project
    # or the open one, with the lines of the game text it changes
    @staticmethod
    def _patch_contents(f) -> tuple[bool, dict[int, bytes], int]:
        """(holds audio, {string table: the table's bytes}, how many other files) of a patch, from the open file f.
        Only the table of contents and the string tables are read (a patch's banks can run to hundreds of MB).
        Raises ValueError for a file that is no game patch."""
        from .game import PATCH_MAGIC, WWISE_BANK, WWISE_DEP, WWISE_STREAM, toc_entries
        from .strings import STRINGS
        head = f.read(72)
        if len(head) < 72 or struct.unpack_from("<I", head)[0] != PATCH_MAGIC:
            raise ValueError("not a game patch")
        nt, nf = struct.unpack_from("<II", head, 4)
        rows = f.read(32 * nt + 80 * nf)
        if len(rows) < 32 * nt + 80 * nf:
            raise ValueError("cut short")
        entries, audio, tables = toc_entries(head + rows), (WWISE_BANK, WWISE_DEP, WWISE_STREAM), {}
        for fid, tid, off, size, *_ in sorted(entries, key=lambda e: e[2]):  # forward through the file
            if tid == STRINGS:
                f.seek(off)
                tables[fid] = f.read(size)
        return any(e[1] in audio for e in entries), tables, sum(e[1] not in (*audio, STRINGS) for e in entries)

    def _mod_lines(self, tables: dict[int, bytes]) -> tuple[list[dict], int, int]:
        """The lines of the game text that a mod's string tables ({table: the table's bytes}) change: [{table, id,
        kind, language, game, mod}] where the mod's text differs from the game's, subtitles first, then the other
        text, each in table and ID order. Also how many of the mod's lines the game doesn't have (they can't come
        in), and how many tables can't be read. Lip-sync tables are left out: they hold timing, not text."""
        from . import strings
        tx = self._texts()
        out, missing, unread = [], 0, 0
        for fid in sorted(tables):
            try:
                mod = strings.parse(tables[fid]).texts
            except (ValueError, struct.error):  # UnicodeDecodeError is a ValueError
                unread += 1
                continue
            try:
                game, kind = tx.table(fid), tx.kind(fid)
            except KeyError:  # a table this game version doesn't have
                missing += len(mod)
                continue
            if kind == "lipsync":
                continue
            for i in sorted(mod):
                if i not in game.texts:
                    missing += 1
                elif mod[i] != game.texts[i]:
                    out.append({"table": str(fid), "id": i, "kind": kind, "language": game.code,
                                "game": game.texts[i], "mod": mod[i]})
        out.sort(key=lambda x: x["kind"] != "subtitles")  # stable: table and ID order stay within each kind
        return out, missing, unread

    def _import_read(self, job, patches: list[Path], home: Path, made: list | None = None, texts=True) -> SimpleNamespace:
        """Patches on disk, read in the order they apply for an import into the project in the folder home: the lines
        of the game text their string tables change (_mod_lines; of two tables with one ID, the later patch's), and
        what each patch that holds audio replaces, adds and sets, its audio decoded into
        home/audio/imported/<archive>-<digest> (_patch_audio). A folder per patch: two mods' patches of one archive
        have the same name, so the name of the folder carries what is in them too (the same patch imported again
        uses the same folder). Returns reads (_patch_audio's answers), dirs (their folders), failed (why a patch's
        audio can't come in), lines, missing, others (files neither audio nor text: a project can't hold them).
        made: gets the folders of audio this reading makes. texts False: the text is left unread (no lines, nothing
        said about it)."""
        tables, others, holds = {}, 0, []
        for path in patches:
            try:
                with open(path, "rb") as fh:
                    audio, found, rest = self._patch_contents(fh)
            except (OSError, ValueError):  # _patch_audio says what is wrong with it
                audio, found, rest = True, {}, 0
            tables.update(found)
            others, holds = others + rest, [*holds, audio]
        lines, missing, unread = self._mod_lines(tables) if tables and texts else ([], 0, 0)
        if lines:
            job.say(ntr("the mod changes {n} line of text", "the mod changes {n} lines of text", len(lines)).format(
                n=len(lines)))
        if missing:
            job.say(ntr("{n} line of text that the game doesn't have, left out",
                        "{n} lines of text that the game doesn't have, left out", missing).format(n=missing))
        read = SimpleNamespace(reads=[], dirs=[], failed=[], lines=lines, missing=missing, others=others + unread)
        for path, audio in zip(patches, holds):
            if not audio:
                continue
            out_dir = home / "audio" / "imported" / f"{path.stem.split('.')[0]}-{_digest(path)}"
            if made is not None and not out_dir.exists():
                made.append(out_dir)
            try:
                read.reads.append(self._patch_audio(path, out_dir, job))
                read.dirs.append(out_dir)
            except EditorError as e:  # the rest of the mod can still come in
                read.failed.append(str(e))
        return read

    @staticmethod
    def _something_in(audio, found, lines, failed, what: str):
        """Refuses an import that would bring nothing in. audio: whether audio comes in (or may, before it is read);
        found: the lines of text the mod changes; lines: those chosen; failed: why a patch's audio couldn't come in
        (the first reason is the message when nothing else can); what: the mod or patch file, as the message names
        it."""
        if audio or lines:
            return
        if found:
            raise EditorError(tr("Choose a line of text to import. The mod has no audio that Audiodiver can bring in."))
        if failed:
            raise EditorError(failed[0])
        raise EditorError(tr("{name} holds no audio or text that Audiodiver can bring in").format(name=what))

    def _put_import(self, p: Project, read, lines, tabs=None) -> int:
        """Puts what _import_read found into a project: each patch's audio (_fill_from_patch, a later patch's over an
        earlier one's) and the lines chosen as text edits, with the game's text as `was`. A project whose tabs leave
        out the Text tab gets it when lines come in (tabs: Settings' list, for a project that leaves the tabs to
        Settings). Returns how many slots it added or changed."""
        added = sum(self._fill_from_patch(p, got, replaced, files) for got, replaced, files, _ in read.reads)
        edits = {(t.table, t.id): t for t in p.texts}
        for x in lines:
            key = (int(x["table"]), x["id"])
            if key in edits:
                edits[key].text, edits[key].was = x["mod"], x["game"]
            else:
                p.texts.append(TextEdit(*key, x["mod"], x["game"]))
        shown = p.tabs if p.tabs is not None else tabs
        if lines and shown is not None and "text" not in shown:
            p.tabs = tab_list([*shown, "text"])
        return added

    # what an option can't hold: an option's patches that set these go into the base mod
    BASE_ONLY = ("additions", "settings", "imported_banks", "curves", "radio_off", "radio_quieter")

    def _put_groups(self, p: Project, plan: list[dict], reads: list[list], f, left: list, copied: list) -> int:
        """Puts a mod's options into a project as groups of Options for Players (combine.group_plan's plan, with
        _import_read's reading of each option's patches in `reads`, in the same order): each option is the base mod
        with its patches over it, kept as what differs from the base mod (options.diff_slot), slots and cue points.
        What an option adds or sets besides that goes into the base mod, as do curves and the radio filter. A slot
        an earlier group already has stays there; a group with nothing in it, or past the limits, is left out. Each
        of these adds a line to `left`. Images the manifest names are copied into the project's folder (`copied`
        gets each file made). Returns how many slots of added audio the options brought in."""
        from . import options as op
        from .arsenal import icon_png
        home, key = p.path.parent, self._target
        claimed = set(op.owned(p.groups, key))
        taken, images, added = {g.id for g in p.groups}, {}, 0

        def image(src: str) -> str:
            """The project's name for an image of the mod ("" when it can't be read)."""
            if not src:
                return ""
            if src not in images:
                images[src] = ""
                name, n = PurePosixPath(src).name, 2
                to = home / "options" / name
                while to.exists():
                    to, n = to.with_name(f"{PurePosixPath(name).stem} {n}{PurePosixPath(name).suffix}"), n + 1
                try:
                    to.parent.mkdir(parents=True, exist_ok=True)
                    to.write_bytes(f.read(src) or b"")
                    copied.append(to)
                    icon_png(to)
                    images[src] = to.relative_to(home).as_posix()
                except (OSError, ValueError):
                    to.unlink(missing_ok=True)
            return images[src]
        for spec, oreads in zip(plan, reads):
            gname = spec["name"][:op.NAME_MAX].strip() or tr("Group {n}").format(n=len(p.groups) + 1)
            if len(p.groups) >= op.MAX_GROUPS:
                left.append(tr("{group}: a mod can have up to {n} groups").format(group=gname, n=op.MAX_GROUPS))
                continue
            g = op.Group(op.slug(gname, taken, "group"), gname, spec["description"][:op.DESCRIPTION_MAX],
                         image(spec["image"]))
            mine, shared, moved = set(), 0, False
            for ospec, read in zip(spec["options"], oreads):
                oname = ospec["name"][:op.NAME_MAX].strip() or tr("Option {n}").format(n=len(g.options) + 1)
                if len(g.options) >= op.MAX_OPTIONS:
                    left.append(tr("{group} / {option}: a group can have up to {n} options").format(
                        group=gname, option=oname, n=op.MAX_OPTIONS))
                    continue
                o = op.Option(op.slug(oname, {x.id for x in g.options} | {op.OFF}, "option"), oname,
                              ospec["description"][:op.DESCRIPTION_MAX], image(ospec["image"]))
                q, was = op.copy(p), op.copy(p)  # was: what the base mod holds, through the same copy
                added += self._put_import(q, read, [])
                self._tidy_cues(q)
                base, now = op.records(was), op.records(q)
                for t in sorted(set(base) | set(now)):
                    d = op.diff_slot(base.get(t, {}), now.get(t, {}))
                    if d is op.UNCHANGED:
                        continue
                    if key(t) in claimed:
                        shared += 1
                        continue
                    o.slots[t] = d
                    mine.add(key(t))
                for seg in sorted(set(p.segment_overrides) | set(q.segment_overrides)):
                    now_pts = q.segment_overrides.get(seg)
                    if p.segment_overrides.get(seg) != now_pts and op.owner_of_cue(p.groups, seg) is None:
                        o.cues[seg] = dict(now_pts or {})
                # an added sound is the base mod's, and so is the audio it plays (without it, _tidy takes it away)
                adds = {key(a.source) for a in q.additions} - {key(a.source) for a in was.additions}
                for t in [t for t in o.slots if key(t) in adds]:
                    op.apply_patch(p, t, o.slots.pop(t))
                    mine.discard(key(t))
                    moved = True
                for k in self.BASE_ONLY:
                    if getattr(q, k) != getattr(was, k):
                        setattr(p, k, getattr(q, k))
                        moved |= k in ("additions", "settings")  # the rest says nothing a player hears
                g.options.append(o)
            if shared:
                left.append(ntr("{group}: {n} sound that an earlier group changes too, left with that group",
                                "{group}: {n} sounds that an earlier group changes too, left with that group",
                                shared).format(group=gname, n=shared))
            if moved:
                left.append(tr("{group}: the sounds and settings it adds went into the base mod").format(group=gname))
            if all(o.empty() for o in g.options):
                left.append(tr("{group}: no audio that Audiodiver can bring in").format(group=gname))
                continue
            claimed |= mine
            taken.add(g.id)
            p.groups.append(g)
            for o in g.options:  # what an option replaces is listed too, so the Audio tab shows it
                v = op.resolve(p, {g.id: o.id}, key)
                self._cover(v)
                p.library = v.library
        return added

    def _import_result(self, read, added: int, lines, project: Path, folder: Path, left=()) -> dict:
        """What an import brought in, as its job's result: {project, imported (the game's sounds given new audio),
        added (the slots of audio the mod adds), skipped (sounds that couldn't be decoded), gains (slots given the
        mod's Make-Up Gain), settings (objects with the mod's other settings), texts (lines of text), left (what
        couldn't come in, a line each), stale, older, others (files neither audio nor text, left out), folder}."""
        n, reads = read.missing, read.reads
        return {"project": str(project),
                "imported": len({s for _, replaced, files, _ in reads for s in replaced if s in files}),
                "added": added, "skipped": sum(r[3] for r in reads),
                "gains": len({c for got, *_ in reads for clips, _ in got.gains.values() for c in clips}),
                "settings": len({o for got, *_ in reads for o, s in got.settings.items() if o not in got.moved or len(s) > 1}),
                "texts": len(lines),
                "left": [*dict.fromkeys(x for got, *_ in reads for x in got.left), *read.failed,
                         *([ntr("{n} line of text that the game doesn't have",
                                "{n} lines of text that the game doesn't have", n).format(n=n)] if n else []), *left],
                "stale": len(set().union(*(got.stale for got, *_ in reads))),
                "older": len(set().union(*(got.older for got, *_ in reads))),
                "others": self._file_lines(0, read.others), "folder": str(folder)}

    def mod_scan(self, path):
        """A mod to import (a .patch_N, a folder or a mod's ZIP): {source, name, description, guid ("" without one),
        icon (whether the manifest names an image: GET /mods/icon serves it), manifest, options (a manifest's, as
        combine_scan gives them), picks (the choice it starts with: the mod manager's, else every Option on with
        its first SubOption), folder (where new projects go)}."""
        from . import combine as cb
        f = self._scan(path)
        opts = cb.options(f.manifest)
        return {"source": str(f.source), "name": f.name or "Imported mod", "description": f.description,
                "guid": f.guid, "icon": bool(f.icon), "manifest": bool(f.manifest), "options": cb.shown(opts),
                "picks": cb.default_picks(opts, self._manager_recorded(f.source, opts)),
                "folder": self.projects_folder()}

    def _mod_parts(self, path, picks, groups=False):
        """(repatch.Found, the keys of the patches the picks deploy, in the order they apply, the groups) of a mod to
        import; picks None: the choice mod_scan starts with. groups: the mod's options are kept as groups of Options
        for Players (combine.group_plan): the keys are the base mod's, then each option's, and the groups are
        group_plan's ([] when the mod comes in as a base mod alone, and always without groups)."""
        from . import combine as cb
        f = self._scan(path)
        if picks is not None and (not isinstance(picks, list) or not all(isinstance(x, str) for x in picks)):
            raise EditorError("A mod's options are a list of their IDs")
        if not isinstance(groups, bool):
            raise EditorError("Keeping the options is on or off")
        opts = cb.options(f.manifest)
        if picks is None:
            picks = cb.default_picks(opts, self._manager_recorded(f.source, opts))
        if not groups:
            return f, cb.parts(f, opts, picks), []
        base, plan = cb.group_plan(f, opts, picks)
        keys = list(dict.fromkeys([*base, *(k for g in plan for o in g["options"] for k in o["keys"])]))
        return f, keys, plan

    def mod_preview(self, path, picks=None, groups=False):
        """What importing a mod with these options brings in, read without decoding any audio: {parts (the patches
        the options deploy, in the order they apply, as "<option> · <file>"), audio (how many of them hold audio),
        texts (the lines of the game text the mod changes, as _mod_lines has them), missing (lines the game doesn't
        have, left out), others (what the patches hold besides audio and text, which a project can't hold), groups
        (with groups: the groups of Options for Players the import makes, [{name, options: [names]}])}. A mod made for
        an older game version carries the text of that version too, and nothing in the files tells those lines from
        the mod's own: the window lists them to choose from (import_mod's texts)."""
        self.require_game()
        f, keys, plan = self._mod_parts(path, picks, groups)
        labels = {k: pt.label for pt in f.patches for k in pt.keys}
        audio, tables, others = self._mod_contents(f, keys)
        lines, missing, unread = self._mod_lines(tables) if tables else ([], 0, 0)
        return {"parts": [" · ".join(x for x in (labels.get(k, ""), PurePosixPath(k).name) if x) for k in keys],
                "audio": audio, "texts": lines, "missing": missing, "others": self._file_lines(0, others + unread),
                "groups": [{"name": g["name"], "options": [o["name"] for o in g["options"]]} for g in plan]}

    def _mod_contents(self, f, keys) -> tuple[int, dict[int, bytes], int]:
        """(how many hold audio, {string table: the table's bytes}, how many other files) of a mod's patches (keys
        of repatch.scan's Found f, in the order they apply; of two tables with one ID, the later patch's), read from
        where they are without decoding any audio. A patch that can't be read counts as audio: the import says what
        is wrong with it."""
        import zipfile
        audio, tables, others = 0, {}, 0
        for key in keys:
            try:
                with f.opened(key) as fh:
                    has, found, rest = self._patch_contents(fh)
            except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                has, found, rest = True, {}, 0
            tables.update(found)
            audio, others = audio + has, others + rest
        return audio, tables, others

    def import_mod(self, path, picks=None, name="", folder="", texts=None, keep_id=True, icon=True, mode="add",
                   tabs=None, groups=False):
        """Imports a mod (a .patch_N, a folder or a mod's ZIP) with the options picked (None: the choice mod_scan
        starts with), as a job: the audio of every patch the options deploy, in the order they apply (as
        import_patch brings it in), and the lines of the game text it changes as text edits (texts: [{table, id}]
        of mod_preview's lines; None: all of them). groups: the options picked keep the mod's structure, as groups of
        Options for Players after the project's own (_put_groups), with every SubOption in them, and the lines of
        text of all of them.

        folder: a new project, <folder>/<name>/<name>.audi by new_project's rules, with the mod's description, the
        mod ID of the manifest (keep_id; else a new one) and the manifest's icon image copied beside it (icon). It
        opens once made, as open_project leaves a project; a failed import leaves nothing of it behind. tabs: the
        tabs it shows, as new_project takes them. Without a folder, the mod goes into the open project as one edit,
        mode "add" or "replace" as import_patch has it (text edits are added either way). A project whose tabs leave
        out the Text tab gets it when lines of text come in. The job's result: _import_result's."""
        from .arsenal import icon_png, name_problem
        import tempfile
        self.require_game()
        f, keys, plan = self._mod_parts(path, picks, groups)
        try:
            chosen = None if texts is None else {(int(x["table"]), int(x["id"])) for x in texts}
        except (TypeError, ValueError, KeyError, OverflowError):
            raise EditorError("Each line of text to import has a table and an ID") from None

        def picked(lines):  # the lines of text chosen of those the mod changes
            return [x for x in lines if chosen is None or (int(x["table"]), x["id"]) in chosen]
        if not isinstance(keep_id, bool) or not isinstance(icon, bool):
            raise EditorError("The choices to keep the mod ID and the icon are on or off")
        if mode not in ("add", "replace"):
            raise EditorError("An import adds to the project or replaces the audio in it")
        if tabs is not None and (tabs := tab_list(tabs)) is None:
            raise EditorError("The tabs are some of " + ", ".join(TABS))
        if not keys:
            raise EditorError(tr("No patch is in the chosen options"))
        audio, tables, _ = self._mod_contents(f, keys)  # a mod with nothing to bring in is refused before the job
        if not audio:
            found = self._mod_lines(tables)[0] if tables else []
            self._something_in(0, found, picked(found), (), f.source.name)
        new = given(folder)
        if new:
            name = str(name or "").strip() or f.name or "Imported mod"
            if problem := name_problem(name):
                raise EditorError(problem)
            audi = self._project_path(out_folder(folder) / f"{name}.audi", True)
            if audi.exists():
                raise EditorError(tr("{file} already exists in {folder}").format(file=audi.name, folder=audi.parent))
        else:
            audi = self._need_project().path
        home = audi.parent

        def run(job):
            fresh, made, copied, left = new and not home.exists(), [], [], []
            try:
                if new:
                    try:
                        home.mkdir(parents=True, exist_ok=True)
                    except OSError as e:
                        raise EditorError(tr("Can't make the folder {folder}: {why}").format(folder=home,
                                                                                            why=os_error(e))) from None
                with tempfile.TemporaryDirectory(prefix="audiodiver-import-", ignore_cleanup_errors=True) as tmp:
                    placed = {key: f.place(key, Path(tmp) / str(n)) for n, key in enumerate(keys)}
                    read = self._import_read(job, [placed[k] for k in (keys if not plan else [])], home, made)
                    oreads = [[self._import_read(job, [placed[k] for k in o["keys"]], home, made, texts=False)
                               for o in g["options"]] for g in plan]
                every = read  # what came in, for the checks and the result: the base mod's and every option's
                if plan:
                    tables = self._mod_contents(f, keys)[1]
                    found_lines, missing, unread = self._mod_lines(tables) if tables else ([], 0, 0)
                    if found_lines:
                        job.say(ntr("the mod changes {n} line of text", "the mod changes {n} lines of text",
                                    len(found_lines)).format(n=len(found_lines)))
                    flat = [r for g in oreads for r in g]
                    every = SimpleNamespace(reads=read.reads + [x for r in flat for x in r.reads],
                                            failed=read.failed + [x for r in flat for x in r.failed],
                                            lines=found_lines, missing=missing,
                                            others=read.others + sum(r.others for r in flat) + unread)
                    read.lines = found_lines
                lines = picked(every.lines)
                self._something_in(every.reads, every.lines, lines, every.failed, f.source.name)
                if not new:
                    if not self.project or self.project.path != audi:
                        raise EditorError(tr("Another project was opened during the import. Open this project again "
                                             "and import again."))
                    count = {}

                    def apply(proj):  # as import_patch
                        if mode == "replace":
                            self._without_audio(proj)
                        count["added"] = self._put_import(proj, read, lines, tabs) + \
                            self._put_groups(proj, plan, oreads, f, left, copied)
                    self._edit("import", apply)
                    return self._import_result(every, count["added"], lines, audi, home, left)
                p = Project(name=name, path=audi, library=[], tabs=tabs, description=f.description,
                            **({"guid": f.guid} if keep_id and f.guid else {}))
                if icon and f.icon:  # beside the project file, under a plain name (any image of that name stays)
                    ext, n = PurePosixPath(f.icon).suffix.lower(), 2
                    to = home / f"icon{ext}"
                    while to.exists():
                        to, n = home / f"icon {n}{ext}", n + 1
                    try:
                        to.write_bytes(f.read(f.icon) or b"")
                        copied.append(to)
                        icon_png(to)  # an image Audiodiver can read
                        p.icon = {"image": to.name}
                    except (OSError, ValueError) as e:
                        to.unlink(missing_ok=True)
                        left.append(tr("the icon ({why})").format(why=os_error(e) if isinstance(e, OSError) else e))
                with self.lock:
                    added = self._put_import(p, read, lines) + self._put_groups(p, plan, oreads, f, left, copied)
                    self._tidy(p)
                    self._tidy_cues(p)
                    self._cover(p)
                if audi.exists():  # made meanwhile: that project stays, and only what this import made goes
                    fresh = False
                    raise EditorError(tr("{file} already exists in {folder}").format(file=audi.name, folder=home))
                p.save()
            except BaseException:
                if new and fresh:
                    shutil.rmtree(home, ignore_errors=True)
                elif new:
                    for d in made:
                        shutil.rmtree(d, ignore_errors=True)
                    for c in copied:
                        c.unlink(missing_ok=True)
                    for d in (home / "audio" / "imported", home / "audio"):
                        try:
                            d.rmdir()  # only an empty one
                        except OSError:
                            pass
                raise
            with self.lock:  # opened, as open_project leaves it: the window reads project_state
                try:
                    self.flush()
                except EditorError:
                    raise EditorError(tr("The new project is in {folder}. It wasn't opened, because the open project "
                                         "couldn't be saved.").format(folder=home)) from None
                self.project, self.undo_stack, self.redo_stack, self.opened_at = p, [], [], _now_ms()
                self.revision += 1
            save_settings(projects_folder=str(home.parent))  # the next new project is offered the same place
            job.say(tr("project {path}").format(path=audi))
            return self._import_result(every, added, lines, audi, home, left)
        return self._start("import", run, title=name if new else f.name or f.source.name)

    # --- repatching (repatch.py): an existing mod rebuilt on the game as it is now
    @staticmethod
    def _repatch_root() -> Path:
        """Where repatched mods go: the folder last chosen, else Documents/Audiodiver/Repatched."""
        from .repatch import documents
        return Path(load_settings().get("repatch_folder") or documents() / "Audiodiver" / "Repatched")

    def repatch_scan(self, path):
        """What repatching `path` (a .patch_N, a folder or a mod's ZIP) would take: its patches, and the name, icon
        and mod id a manifest gives."""
        from .repatch import RepatchError, scan
        try:
            f = scan(path)
        except RepatchError as e:
            raise EditorError(str(e)) from None
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=Path(str(path)).name,
                                                                   why=os_error(e))) from None

        def patch(p):  # audio: whether repatching changes it (one without stays as it is); others go in as they were
            kinds = [self._kinds(f, key) for key in p.keys]
            return {"key": p.key, "label": p.label, "files": len(p.keys), "audio": any(k[0] for k in kinds),
                    "others": self._file_lines(sum(k[1] for k in kinds), sum(k[2] for k in kinds))}
        return {"source": str(f.source), "name": f.name or "Repatched mod", "description": f.description,
                "guid": bool(f.guid), "icon": bool(f.icon), "manifest": bool(f.manifest), "zip": f.is_zip,
                "folder": str(self._repatch_root()), "patches": [patch(p) for p in f.patches]}

    def check_mods(self):
        """The installed mods (the game's data folder and the mod managers' libraries) checked for sound banks of an older
        game version (installed.check), as a job: its result lists each mod with sound banks, worst first."""
        from .installed import check
        self.require_game()
        if any(j.kind == "check" and j.state == "running" for j in self.jobs.values()):
            raise EditorError(tr("The installed mods are being checked already"))

        def run(job):
            def progress(doing, done, total):
                job.total = total
                job.step(doing, done)
            return check(self.ix, self.ix.game.data, step=progress)
        return self._start("check", run, title=tr("installed mods"))

    @staticmethod
    def _kinds(found, key) -> tuple[bool, int, int]:
        """(holds audio, string tables, other files) of a mod's patch. One that can't be read counts as audio: kept
        as it was, it may be a mod's old sound banks, where a patch of models or textures alone is fine as it is."""
        from .game import WWISE_BANK, WWISE_DEP, WWISE_STREAM, toc_entries
        from .strings import STRINGS
        try:
            types = [tid for _, tid, *_ in toc_entries(found.read(key) or b"")]
        except Exception:  # noqa: BLE001 (a patch that can't be read says so when it is repatched)
            return True, 0, 0
        audio = (WWISE_BANK, WWISE_DEP, WWISE_STREAM)
        return (any(t in audio for t in types), sum(t == STRINGS for t in types),
                sum(t not in (*audio, STRINGS) for t in types))

    @staticmethod
    def _not_audio_counts(found, key) -> tuple[int, int]:
        """(string tables, other files) in a mod's patch: what it holds besides audio."""
        return Session._kinds(found, key)[1:]

    @staticmethod
    def _file_lines(texts: int, rest: int) -> list[str]:
        """What a mod holds besides its audio, which a repatch or a combine carries as it was ("2 string tables")."""
        return ([ntr("{n} string table", "{n} string tables", texts).format(n=texts)] if texts else []) + \
               ([ntr("{n} other file, such as models or textures", "{n} other files, such as models or textures",
                     rest).format(n=rest)] if rest else [])

    @staticmethod
    def _carried_lines(carried) -> list[str]:
        """_file_lines of carried files (patch.Carried; one of an id counts once)."""
        from .strings import STRINGS
        kinds = {(c.tid, c.fid) for c in carried}
        texts = sum(t == STRINGS for t, _ in kinds)
        return Session._file_lines(texts, len(kinds) - texts)

    @staticmethod
    def _carried(paths) -> list:
        """The files besides audio of these patches on disk (patch.carried_of), in order: of two with one id, the
        later patch's goes in."""
        from .patch import carried_of
        out = []
        for path in paths:
            try:
                out += carried_of(str(path))
            except (ValueError, OSError, struct.error) as e:
                raise EditorError(tr("The files besides audio can't be read: {why}").format(why=e)) from None
        return out

    def repatch(self, path, name="", folder="", every_bank=False, remember=True):
        """Rebuilds a mod on the game as it is now, as the one mod it was. Each of its patches is imported into a
        project of its own (in a temp folder, gone after) and made again on the current game's banks; the new ZIP,
        the only thing left in the repatch folder, is the mod as it was, with a manifest's options, files and id kept
        (repatch.repackage), those patches in place of the old ones. Without a manifest it is a mod manager ZIP,
        one option per patch. A patch that can't be repatched stays as it was in a mod of several, and the result
        says so. every_bank: the mod's sounds go into every bank that has them, not only the banks the mod patched
        (build.reach). remember: a folder given becomes the one Repatch starts on (the command line leaves it)."""
        self.require_game()
        f, name = self._repatch_mod(path, name)
        root = self._repatch_folder(folder, every_bank, remember)
        return self._start("repatch", lambda job: self._repatch_run(job, f, name, root, every_bank), title=name)

    def repatch_list_scan(self, paths):
        """repatch_scan of each mod the paths hold (repatch.mods_in: a folder of mods gives each of them), each once;
        the paths that can't be read as a mod are listed with why."""
        from .repatch import mods_in
        if isinstance(paths, str):
            paths = [paths]
        mods, failed, seen = [], [], set()
        for path in paths or []:
            for mod in mods_in(path):
                if str(mod).lower() in seen:
                    continue
                seen.add(str(mod).lower())
                try:
                    mods.append(self.repatch_scan(mod))
                except EditorError as e:
                    failed.append({"path": str(mod), "error": str(e)})
        return {"mods": mods, "failed": failed}

    def repatch_list(self, items, folder="", every_bank=False):
        """Repatches several mods one after another as one job (items: [{"path", "name"}]), each into its own ZIP as
        repatch makes it. A mod that fails says why in the result, and the next one goes on; Cancel stops them all.
        The result lists each mod with what repatch gives for it ("made"), or its error."""
        self.require_game()
        if not items or not isinstance(items, list):
            raise EditorError(tr("Choose the mods to repatch"))
        root = self._repatch_folder(folder, every_bank, True)
        todo = []  # (path, scan or None, name or why it can't be read)
        for it in items:
            path, name = str(it.get("path") or ""), it.get("name") or ""
            try:
                todo.append((path, *self._repatch_mod(path, name)))
            except EditorError as e:
                if e.__cause__ is None:  # a name that can't be a file's: the window fixes that first
                    raise
                todo.append((path, None, str(e)))  # can't be read now: said in the result

        def run(job):
            out = []
            for i, (path, f, name) in enumerate(todo):
                job.prefix = tr("{n} of {total}, {name}: ").format(n=i + 1, total=len(todo), name=name if f else Path(path).name)
                job.say(tr("=== {name} ({n} of {total})").format(name=name if f else path, n=i + 1, total=len(todo)))
                job.done, job.total = 0, 0
                if f is None:
                    job.say(tr("failed: {why}").format(why=name))
                    out.append({"source": path, "name": Path(path).name, "error": name})
                    continue
                try:
                    out.append({"source": path, "name": name, "made": self._repatch_run(job, f, name, root, every_bank)})
                except Cancelled:
                    raise
                except Exception as e:  # noqa: BLE001 (one mod's fault stops only that mod)
                    if not isinstance(e, EditorError):
                        log.exception("repatching %s failed", path)
                    job.say(tr("failed: {why}").format(why=plain(e)))
                    out.append({"source": path, "name": name, "error": plain(e)})
            job.prefix = ""
            return {"mods": out}
        title = ntr("{n} mod", "{n} mods", len(todo)).format(n=len(todo))
        return self._start("repatch", run, title=title)

    def _repatch_mod(self, path, name=""):
        """(repatch.scan of the mod, the name its ZIP gets), or EditorError."""
        from .arsenal import name_problem
        from .repatch import RepatchError, scan
        try:
            f = scan(path)
        except RepatchError as e:
            raise EditorError(str(e)) from e
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=Path(str(path)).name, why=os_error(e))) from e
        name = str(name or "").strip() or f.name or "Repatched mod"
        if problem := name_problem(name):
            raise EditorError(problem)
        return f, name

    def _repatch_folder(self, folder, every_bank, remember) -> Path:
        """Where repatched mods go, checked, and no build or repatch running."""
        from .game import in_game_folder
        root = Path(folder) if given(folder) else self._repatch_root()
        if not root.is_absolute():
            raise EditorError(tr("Choose where repatched mods go (a full path)"))
        if in_game_folder(root, self.ix.game.data):
            raise EditorError(tr("{folder} is inside the game folder, and Audiodiver never writes there").format(
                folder=root))
        if any(j.kind in ("build", "repatch") and j.state == "running" for j in self.jobs.values()):
            raise EditorError(tr("A build is already running"))
        if given(folder) and remember:
            save_settings(repatch_folder=str(root))
        if not isinstance(every_bank, bool):
            raise EditorError("Every bank is on or off")
        return root

    def _repatch_run(self, job, f, name, root: Path, every_bank) -> dict:
        """The repatch of one mod (repatch.scan's f) into root/<name>.zip, in a running job: what repatch's result is."""
        import tempfile
        from .arsenal import default_icon, package
        from .build import PATCH, BuildError, make_patch
        from .repatch import clean_name, repackage
        several = len(f.patches) > 1

        def one(job, pt, scratch: Path) -> dict:
            """A patch imported into a project in scratch and made again into scratch/out (with the patches loaded
            over it, pt.also, imported after it: one part of the mod, one patch)."""
            home = scratch / "project"
            home.mkdir(parents=True)
            p = Project(name=name, path=home / "repatch.audi", library=[], every_bank=every_bank)
            placed = [f.place(key, scratch / "in" / str(k)) for k, key in enumerate(pt.keys)]
            reads = [self._patch_audio(at, home / "audio" / "imported", job) for at in placed]
            carried = self._carried(placed)
            with self.lock:
                added = sum(self._fill_from_patch(p, got, replaced, files) for got, replaced, files, _ in reads)
                self._tidy(p)
                self._tidy_cues(p)
                self._cover(p)

            def progress(doing, done=None, total=None):
                if total:
                    job.total = total
                job.step(doing, done)
            (scratch / "out").mkdir(parents=True)
            try:
                make_patch(p, self.ix, scratch / "out", log=job.say, step=progress, listed=self._listed_banks(p),
                           carried=carried)
            except BuildError as e:
                raise EditorError(str(e)) from None
            return {"label": pt.label,
                    "imported": len({s for _, replaced, files, _ in reads for s in replaced if s in files}),
                    "added": added, "skipped": sum(r[3] for r in reads), "settings": len(p.settings),
                    "left": [x for got, *_ in reads for x in got.left],
                    "stale": len(set().union(*(got.stale for got, *_ in reads))),
                    "older": len(set().union(*(got.older for got, *_ in reads))),
                    "others": self._carried_lines(carried), "kept": "", "audio": True,
                    "patch": str(scratch / "out" / PATCH)}

        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise EditorError(tr("Can't make the folder {folder}: {why}").format(folder=root,
                                                                                why=os_error(e))) from None
        n = 1
        while (zip_path := root / (f"{name}.zip" if n == 1 else f"{name} {n}.zip")).exists():
            n += 1
        partial = zip_path.with_name(f".{zip_path.name}.partial")  # the ZIP shows up whole or not at all
        with tempfile.TemporaryDirectory(prefix="audiodiver-repatch-", ignore_cleanup_errors=True) as tmp:
            parts = []
            for i, pt in enumerate(f.patches):
                if several:
                    job.say(tr("--- {name} ({n} of {total})").format(name=pt.label or pt.key, n=i + 1,
                                                                    total=len(f.patches)))
                try:
                    parts.append(one(job, pt, Path(tmp) / str(i)))
                except EditorError as e:
                    if not several:
                        raise
                    job.say(tr("kept as it was: {why}").format(why=e))
                    parts.append({"label": pt.label or pt.key, "kept": str(e), "others": [], "left": [],
                                  "audio": any(self._kinds(f, key)[0] for key in pt.keys)})
            if not any(x["audio"] for x in parts):
                raise EditorError(tr("The mod has no audio to repatch"))
            if all(x["kept"] for x in parts):
                raise EditorError(parts[0]["kept"])
            job.step(tr("Packing the ZIP"))
            try:
                made = [(pt, x) for pt, x in zip(f.patches, parts) if not x["kept"]]
                if f.manifest:  # a part's patches built into its first one's place
                    repackage(f, partial, {pt.key: Path(x["patch"]) for pt, x in made}, name,
                              gone=[key for pt, _ in made for key in pt.also])
                else:  # no manifest: an Arsenal ZIP, each part an option of its own
                    icon = Path(tmp) / "icon.png"
                    icon.write_bytes(default_icon())
                    options = []
                    for i, (pt, x) in enumerate(zip(f.patches, parts)):
                        label = clean_name(pt.label.replace("/", " ")) or name
                        if not x["kept"]:
                            options.append({"name": label, "description": "", "folder": Path(x["patch"]).parent})
                            continue
                        for k, key in enumerate(pt.keys):  # as it was, each patch an option
                            src = Path(tmp) / str(i) / "kept" / str(k)
                            f.place(key, src)
                            for kept in src.iterdir():
                                kept.rename(src / (PATCH + kept.name[len(Path(key).name):]))
                            options.append({"name": f"{label} {k + 1}" if pt.also else label,
                                            "description": "", "folder": src})
                    package(partial, name=name, guid=str(uuid.uuid4()), icon=icon, options=options)
                os.replace(partial, zip_path)
            except OSError as e:
                raise EditorError(tr("Can't write the ZIP into {folder}: {why}").format(folder=root,
                                                                                       why=os_error(e))) from None
            finally:
                partial.unlink(missing_ok=True)
        for x in parts:
            x.pop("patch", None)
        job.say(tr("{path} ({mb} MB)").format(path=zip_path, mb=f"{zip_path.stat().st_size / 1e6:.1f}"))
        return {"name": name, "zip": str(zip_path), "mb": round(zip_path.stat().st_size / 1e6, 1),
                "kept_id": bool(f.manifest and f.guid), "manifest": bool(f.manifest), "parts": parts}

    # --- Patch Content (patchcontent.py): new audio for the sounds inside a mod, on the mod's own banks
    def content_scan(self, path):
        """What a mod's patches (a .patch_N, a folder or a mod's ZIP) hold for Tools ▸ Patch Content: each sound with
        the banks it is in, how long it plays and whether the current game has it. The mod stays read for
        content_preview and content_write."""
        from .patchcontent import ContentError, read
        from .repatch import RepatchError, scan
        try:
            c = read(scan(path), self.ix)
        except (RepatchError, ContentError) as e:
            raise EditorError(str(e)) from None
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=Path(str(path)).name, why=os_error(e))) from None
        with self.lock:
            if self._content:
                self._content.close()
            self._content = c
        return self._content_json(c)

    def _in_game(self, sid: int) -> bool:
        try:
            return bool(self.ix) and self.ix.resolve(sid) is not None
        except KeyError:
            return False

    def _content_bank(self, c, bid: int) -> str:
        """A bank of a mod by name: as the Library names it, else by the path name the mod spells, else by its ID."""
        from .titles import title
        if self.lib and self.ix and bid in self.ix.banks:
            return self.lib.bank_label(bid)
        if path := c.banks.get(bid):
            return title(path.rsplit("/", 1)[-1].replace("_", " "))
        return tr("Bank {id}").format(id=bid)

    def _content_json(self, c) -> dict:
        f, sounds = c.found, []
        for sid, s in sorted(c.sounds.items(), key=lambda x: (self._in_game(x[0]), x[0])):
            here = self._in_game(sid)
            name = ""
            if here and self.lib:
                item = next((p["item"] for p in self.lib.places(sid) if p.get("item") in self.lib.items), None)
                name = self.lib.items[item]["full"] if item else ""
            sounds.append({"source": str(sid), "name": name, "banks": sorted({self._content_bank(c, b) for b in s.banks}),
                           "kind": s.kind, "duration_ms": round(s.duration_ms, 1), "in_game": here})
        return {"source": str(f.source), "name": f.name or "Patched mod", "manifest": bool(f.manifest), "zip": f.is_zip,
                "guid": bool(f.guid), "folder": str(self._repatch_root()), "patches": len(c.files), "banks": len(c.banks),
                "sounds": sounds}

    def content_preview(self, source):
        """The mod's audio of one of its sounds as a WAV to play (/audio/file), from the mod content_scan read."""
        from .patchcontent import ContentError, preview
        c = self._content
        if c is None:
            raise EditorError(tr("Choose a mod first"))
        try:
            return {"path": str(preview(c, int(source), self.ix))}
        except ContentError as e:
            raise EditorError(str(e)) from None
        except (subprocess.CalledProcessError, OSError):
            raise EditorError(tr("Can't decode sound {id}").format(id=source)) from None

    def content_audio(self, path):
        """Checks a file chosen as new audio in Patch Content before it is taken: it is there, and without ffmpeg
        (Audiodiver Utils) it is a .wem or a 16-bit WAV at 48 kHz, mono or stereo, which encode without converting."""
        if not given(path) or not Path(path).is_file():
            raise EditorError(tr("{path} wasn't found").format(path=path))
        if problem := _unconvertible([str(path)]):
            raise EditorError(problem)
        return {"path": str(path)}

    def content_write(self, choices, name="", folder="", remember=True):
        """The mod content_scan read, made again with new audio: choices {source: an audio file, or "" for silence}.
        Each patch with one of those sounds is written again, the new audio in every bank and stream that has it and
        everything else as it was (patchcontent.rewrite), and checked. The ZIP is the mod as it was, its manifest,
        options, files and ID kept (repatch.repackage); without a manifest it is a mod manager ZIP with an option for
        each part. A job; its result names the ZIP."""
        import tempfile
        from .arsenal import default_icon, name_problem, package
        from .audio import silence_wav
        from .build import PATCH, encode_cached
        from .game import in_game_folder
        from .patch import Replacement
        from .patchcontent import rewrite, streams_for, verify
        from .repatch import clean_name, repackage
        c = self._content
        if c is None:
            raise EditorError(tr("Choose a mod first"))
        if not isinstance(choices, dict) or not choices:
            raise EditorError(tr("Give a sound new audio first"))
        picked = {}
        for k, v in choices.items():
            if not str(k).isdigit() or int(k) not in c.sounds:
                raise EditorError(tr("The mod has no sound {id}").format(id=k))
            if given(v) and not Path(v).is_file():
                raise EditorError(tr("{path} wasn't found").format(path=v))
            picked[int(k)] = str(v) if given(v) else ""
        if problem := _unconvertible([v for v in picked.values() if v]):
            raise EditorError(problem)
        f = c.found
        name = str(name or "").strip() or f.name or "Patched mod"
        if problem := name_problem(name):
            raise EditorError(problem)
        root = Path(folder) if given(folder) else self._repatch_root()
        if not root.is_absolute():
            raise EditorError(tr("Choose where the mod goes (a full path)"))
        if self.ix and in_game_folder(root, self.ix.game.data):
            raise EditorError(tr("{folder} is inside the game folder, and Audiodiver never writes there").format(folder=root))
        if any(j.kind in ("build", "repatch", "content") and j.state == "running" for j in self.jobs.values()):
            raise EditorError(tr("A build is already running"))
        if given(folder) and remember:
            save_settings(repatch_folder=str(root))

        def run(job):
            reps = {}
            job.total = len(picked) + len(c.files) + 1
            for i, (sid, src) in enumerate(sorted(picked.items())):
                job.step(tr("Encoding {name}").format(name=Path(src).name if src else tr("silence")), i)
                try:
                    data = wem.with_codebook_hash(encode_cached(Path(src) if src else silence_wav(), log=job.say))
                except (subprocess.CalledProcessError, OSError, ValueError):
                    raise EditorError(tr("{name}: can't read the audio in {file}").format(
                        name=sid, file=Path(src).name if src else tr("silence"))) from None
                reps[sid] = Replacement(sid, data, mute=not src)
            streams_of = streams_for(c, reps, self.ix)
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise EditorError(tr("Can't make the folder {folder}: {why}").format(folder=root, why=os_error(e))) from None
            n = 1
            while (zip_path := root / (f"{name}.zip" if n == 1 else f"{name} {n}.zip")).exists():
                n += 1
            partial = zip_path.with_name(f".{zip_path.name}.partial")
            with tempfile.TemporaryDirectory(prefix="audiodiver-content-", ignore_cleanup_errors=True) as tmp:
                rebuilt, banks = {}, set()
                for i, (key, src) in enumerate(c.files.items()):
                    job.step(tr("Writing {file}").format(file=Path(key).name), len(picked) + i)
                    mine = {sid: r for sid, r in reps.items() if key in c.sounds[sid].keys}
                    if not mine:
                        continue  # stays as it was
                    out = Path(tmp) / str(i) / PATCH
                    out.parent.mkdir(parents=True)
                    edits = rewrite(src, out, mine, {sid: streams_of[sid] for sid in mine})
                    if problems := verify(src, out, mine, {sid: streams_of[sid] for sid in mine}):
                        raise EditorError(tr("The patch failed verification:") + "\n  " + "\n  ".join(problems))
                    rebuilt[key] = out
                    banks |= set(edits)
                    job.say(ntr("{file}: new audio in {n} bank", "{file}: new audio in {n} banks", len(edits)).format(
                        file=Path(key).name, n=len(edits)))
                job.step(tr("Packing the ZIP"), job.total - 1)
                try:
                    if f.manifest:
                        repackage(f, partial, rebuilt, name)
                    else:  # an option for each part of the mod, as Repatch packs a mod without a manifest
                        icon = Path(tmp) / "icon.png"
                        icon.write_bytes(default_icon())
                        options = []
                        for i, pt in enumerate(f.patches):
                            label = clean_name(pt.label.replace("/", " ")) or name
                            for k, key in enumerate(pt.keys):
                                folder_k = Path(tmp) / f"o{i}-{k}"
                                folder_k.mkdir()
                                for suffix in ("", ".stream", ".gpu_resources"):
                                    made = Path(str(rebuilt.get(key, c.files[key])) + suffix)
                                    if made.is_file():
                                        shutil.copyfile(made, folder_k / (PATCH + suffix))
                                options.append({"name": f"{label} {k + 1}" if pt.also else label, "description": "",
                                                "folder": folder_k})
                        package(partial, name=name, guid=str(uuid.uuid4()), icon=icon, options=options)
                    os.replace(partial, zip_path)
                except OSError as e:
                    raise EditorError(tr("Can't write the ZIP into {folder}: {why}").format(folder=root, why=os_error(e))) from None
                finally:
                    partial.unlink(missing_ok=True)
            job.say(tr("{path} ({mb} MB)").format(path=zip_path, mb=f"{zip_path.stat().st_size / 1e6:.1f}"))
            return {"name": name, "zip": str(zip_path), "mb": round(zip_path.stat().st_size / 1e6, 1), "sounds": len(reps),
                    "patches": len(rebuilt), "banks": len(banks), "kept_id": bool(f.manifest and f.guid),
                    "manifest": bool(f.manifest)}
        return self._start("content", run, title=name)

    # --- combining mods (combine.py): several mods in one, built on the game as it is now
    COMBINE_KEPT = 64  # patches read for Combine kept in memory (combine.Part: no audio, the WAVs are on disk)

    @staticmethod
    def _combine_root() -> Path:
        """Where combined mods go: the folder last chosen, else Documents/Audiodiver/Combined."""
        from .repatch import documents
        return Path(load_settings().get("combine_folder") or documents() / "Audiodiver" / "Combined")

    def combine_folder(self) -> str:
        """Where combined mods go (made when asked for, so the dialog can start in it)."""
        from .repatch import documents
        f = self._combine_root()
        try:
            f.mkdir(parents=True, exist_ok=True)
        except OSError:  # a drive that is gone
            f = documents()
        return str(f)

    @staticmethod
    def _scan(path):
        from .repatch import RepatchError, scan
        try:
            return scan(path)
        except RepatchError as e:
            raise EditorError(str(e)) from None
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=Path(str(path)).name,
                                                                   why=os_error(e))) from None

    @staticmethod
    def _manager_recorded(source: Path, opts) -> list[str] | None:
        """What a mod manager's library records as chosen for the mod at source, as picks; None for a mod that isn't
        in a library, or an entry nothing can be read from (combine.recorded_picks)."""
        from . import combine as cb
        from . import projectfiles as pf
        from .installed import manager_entries
        if not opts:
            return None
        for name, folder, entry in manager_entries():
            if pf.key(folder) == pf.key(source):
                picks = cb.recorded_picks(entry, opts)
                log.info("combine: the library's entry for %s has the keys %s; the recorded choice was %s", name,
                         sorted(map(str, entry)), "read" if picks is not None else "not found")
                return picks
        return None

    def combine_scan(self, path):
        """A mod to combine (a .patch_N, a folder or a mod's ZIP): {source, name, description, manifest, others
        (what it holds besides audio, which goes in as it was), options (a manifest's: [{id, name, sub: [{id, name}]}]),
        picks (the choice it starts with: the mod manager's, else every Option on with its first SubOption)}."""
        from . import combine as cb
        f = self._scan(path)
        opts = cb.options(f.manifest)
        counts = [self._not_audio_counts(f, k) for p in f.patches for k in p.keys]
        texts, rest = sum(c[0] for c in counts), sum(c[1] for c in counts)
        return {"source": str(f.source), "name": f.name or "Mod", "description": f.description,
                "manifest": bool(f.manifest), "others": self._file_lines(texts, rest),
                "options": cb.shown(opts), "picks": cb.default_picks(opts, self._manager_recorded(f.source, opts))}

    def combine_installed(self):
        """The mods in the mod managers' libraries, to combine: {mods: [{name, source, deployed}], library: whether
        one was found}. deployed: one of the mod's patches is in the game's data folder (the same file)."""
        from .installed import deployed, manager_entries, same_file
        from .repatch import PATCH_RE
        data = self.ix.game.data if self.ix else Path(self.game_where["path"]) if self.game_where.get("path") else None
        sizes = {}
        try:
            for f in deployed(data) if data else []:
                sizes.setdefault(f.stat().st_size, []).append(f)
        except OSError:
            sizes = {}
        entries, mods = manager_entries(), []
        for name, folder, _ in entries:
            on = False
            for f in folder.rglob("*") if sizes else []:
                try:
                    if PATCH_RE.search(f.name) and f.is_file() and \
                            any(same_file(f, q) for q in sizes.get(f.stat().st_size, ())):
                        on = True
                        break
                except OSError:
                    continue
            mods.append({"name": name, "source": str(folder), "deployed": on})
        return {"mods": mods, "library": bool(entries)}

    @staticmethod
    def _combine_list(mods) -> list[tuple[str, list[str] | None]]:
        """The mods to combine as the window sends them ([{source, picks}]), checked: [(source, picks or None)]."""
        if not isinstance(mods, list) or not mods:
            raise EditorError(tr("Choose the mods to combine"))
        out = []
        for m in mods:
            if not isinstance(m, dict) or not given(m.get("source")):
                raise EditorError("Each mod to combine is a patch file, a folder or a ZIP")
            picks = m.get("picks")
            if picks is not None and (not isinstance(picks, list) or not all(isinstance(x, str) for x in picks)):
                raise EditorError("A mod's options are a list of their IDs")
            out.append((str(m["source"]), picks))
        return out

    def _combine_part(self, job, f, key: str, scratch: Path):
        """One patch of a mod, read for Combine: (its digest, combine.Part). A patch is kept by its digest, and known
        by where it is and its time, so a mod read once is read again only after the game changed or its WAVs were
        cleared from the cache."""
        from . import combine as cb
        try:
            if f.is_zip:
                st, path = f.source.stat(), None
                stamp = (str(f.source), st.st_mtime_ns, st.st_size, key)
            else:
                path = f.place(key, scratch)
                stream = path.with_name(path.name + ".stream")
                stamp = (str(path), path.stat().st_mtime_ns, path.stat().st_size,
                         *((stream.stat().st_mtime_ns, stream.stat().st_size) if stream.is_file() else ()))
            version = self.ix.game.version
            digest = self._combine_ids.get(stamp)
            if digest is None:
                path = path or f.place(key, scratch / uuid.uuid4().hex[:8])
                digest = self._combine_ids[stamp] = _digest(path)
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=f.name, why=os_error(e))) from None
        out_dir = CACHE_DIR / "combine" / digest
        kept = self._combine_parts.get(digest)
        if kept and kept[0] == version and (not kept[1].files or (out_dir / ".done").is_file()):
            self._combine_parts.move_to_end(digest)
            return digest, kept[1]
        if path is None:
            path = f.place(key, scratch / uuid.uuid4().hex[:8])
        try:
            part = cb.part_of(*self._patch_audio(path, out_dir, job, reuse=True))
        except EditorError as e:  # nothing it can bring in, or no game patch at all: said with the mod
            part = cb.Part(error=str(e))
        part.texts, part.rest = self._not_audio_counts(f, key)
        self._combine_parts[digest] = (version, part)
        while len(self._combine_parts) > self.COMBINE_KEPT:
            self._combine_parts.popitem(last=False)
        return digest, part

    def _combine_gather(self, job, mods) -> list[dict]:
        """Each mod to combine read (what was read before is used again): [{source, name, chosen (its options by
        name), parts: [(key, digest, combine.Part)], left, sounds}]."""
        import tempfile
        from . import combine as cb
        out = []
        with tempfile.TemporaryDirectory(prefix="audiodiver-combine-", ignore_cleanup_errors=True) as tmp:
            for n, (source, picks) in enumerate(mods):
                f = self._scan(source)
                opts = cb.options(f.manifest)
                if picks is None:
                    picks = cb.default_picks(opts, self._manager_recorded(f.source, opts))
                name = f.name or Path(source).stem
                job.say(tr("--- {name} ({n} of {total})").format(name=name, n=n + 1, total=len(mods)))
                parts = []
                for key in cb.parts(f, opts, picks):
                    job.step(tr("Reading {name}").format(name=name))
                    parts.append((key, *self._combine_part(job, f, key, Path(tmp))))
                pts = [pt for *_, pt in parts]
                left = list(dict.fromkeys(x for pt in pts for x in pt.left))
                left += [pt.error for pt in pts if pt.error and not (pt.texts or pt.rest)]  # those go in as they were
                if not parts:
                    left.append(tr("No patch is in the chosen options"))
                sounds = set().union(*(set(pt.replaced) | {t[2] for t in pt.takes if t[2] in pt.files}
                                       | {o[1] for o in pt.own if o[1] in pt.files} for pt in pts))
                out.append({"source": str(f.source), "name": name, "chosen": cb.labels(opts, picks), "parts": parts,
                            "left": left, "sounds": len(sounds)})
        return out

    def _plays(self, oids) -> dict[int, list[int]]:
        """{object: the clips it plays} as the first bank with a copy of it has it: a Sound's clip, a music track's,
        and the clips of the Sounds below a container. Each bank is read once."""
        from . import bank as wbank
        from .addition import CONTAINERS, is_audio, parent_of
        by_bank = {}
        for oid in oids:
            if banks := self.ix.copies(oid):
                by_bank.setdefault(banks[0], []).append(oid)
        out = {}
        for bid, here in by_bank.items():
            parent, clips = {}, {}
            for oid, (t, body) in wbank.parse(self.ix.bank_files(bid)[0])[1].items():
                try:
                    if t == wbank.SOUND and is_audio(body):
                        clips[oid], parent[oid] = [wbank.SOURCE.unpack_from(body, 0)[2]], parent_of(t, body)
                    elif t == wbank.MUSIC_TRACK:
                        clips[oid] = wbank.source_ids(t, body)
                    elif t in CONTAINERS:
                        parent[oid] = parent_of(t, body)
                except Exception:  # noqa: BLE001 (an object this reading doesn't know: it plays nothing here)
                    continue
            for oid in here:
                if oid in clips:
                    out[oid] = clips[oid]
                    continue
                below = []
                for o, c in clips.items():
                    cur, seen = parent.get(o), set()
                    while cur and cur not in seen:
                        if cur == oid:
                            below += c
                            break
                        seen.add(cur)
                        cur = parent.get(cur)
                out[oid] = below
        return out

    def _slot_label(self, sid: int, views: dict, of: int | None = None) -> str:
        """A sound as the Library shows its slot: the music and its segment, or the sound and take in its bank. of: an
        object that plays it (a setting's), named by the slot only when it is the Sound the slot names, else by the
        group (a container: the sound whose takes it holds)."""
        for place in self.lib.places(sid):
            cue = place["cue"]
            if cue not in views:
                try:
                    views[cue] = self.catalog.cue(int(cue)) if cue.isdigit() else self.lib.view(cue)
                except (KeyError, ValueError):
                    views[cue] = None
            v = views[cue]
            for g in (v or {}).get("segments_detail", []):
                for st in g["stems"]:
                    if any(sl["source"] == str(sid) for sl in st["slots"]):
                        sl = next(sl for sl in st["slots"] if sl["source"] == str(sid))
                        take = (sl.get("label") or "") if of is None or sl.get("object") == str(of) else ""
                        bits = [v["name"] if cue.isdigit() else "", g["name"], take]
                        return " · ".join(dict.fromkeys(b for b in bits if b))
        return tr("Sound {id}").format(id=sid)

    def _combine_clashes(self, read):
        """(the mods' effects, their clashes, {object: the clash its settings go with}) of what _combine_gather read."""
        from . import combine as cb
        effects = [cb.effect([pt for *_, pt in m["parts"]]) for m in read]
        found, follows = cb.clashes(effects, self._plays)
        return effects, found, follows

    def _combine_result(self, read, effects, found) -> dict:
        """combine_read's answer: the mods, and the clashes grouped by the Index item they belong to."""
        from . import combine as cb
        from .audio import duration_ms
        views, groups = {}, {}
        sounds = self._plays({c["key"] for c in found if c["kind"] == "clip"})  # a Sound -> its clip
        objects = self._plays({c["key"][0] for c in found if c["kind"] == "setting"})
        for c in found:
            kind, key = c["kind"], c["key"]
            src = key if kind == "sound" else next(iter((sounds if kind == "clip" else objects).get(
                key if kind == "clip" else key[0], [])), None)
            label = self._slot_label(src, views, key[0] if kind == "setting" else None) if src is not None else \
                tr("Object {id}").format(id=key[0] if kind == "setting" else key)
            versions = []
            for m in c["mods"]:
                e, parts = effects[m], read[m]["parts"]
                if kind == "setting":
                    versions.append({"mod": m, "value": round(e.settings[key[0]][key[1]][1], 4)})
                    continue
                n, clip = (e.replaced[key][0], key) if kind == "sound" else e.own[key][:2]
                wav = parts[n][2].files[clip]
                versions.append({"mod": m, "audio": str(wav), "ms": duration_ms(wav)})
            item = (self.lib.home(src) or "") if src is not None else ""
            # a setting says which (`setting`, also at the end of the label) and the unit of its values (`unit`)
            setting = {"setting": cb.prop_name(key[1]), "unit": cb.prop_unit(key[1])} if kind == "setting" else {}
            groups.setdefault(item, []).append({
                "id": c["id"], "kind": kind, "label": label + (f" · {setting['setting']}" if setting else ""), **setting,
                **({"source": str(src)} if src is not None else {}), "versions": versions, "winner": c["mods"][-1]})
        order, kinds = self.lib.order, {"sound": 0, "clip": 1, "setting": 2}

        def item_name(i):
            try:
                return self._list_name(i) if i else tr("Other Sounds")
            except KeyError:
                return i
        return {"mods": [{"source": m["source"], "name": m["name"], "left": m["left"], "sounds": m["sounds"]}
                         for m in read],
                "groups": [{"item": i, "name": item_name(i),
                            "clashes": sorted(groups[i], key=lambda x: (kinds[x["kind"]], x["label"]))}
                           for i in sorted(groups, key=lambda i: (i == "", i not in order, order.get(i, 0), i))]}

    def _combine_busy(self, kinds, what):
        if any(j.kind in kinds and j.state == "running" for j in self.jobs.values()):
            raise EditorError(what)

    def combine_read(self, mods):
        """Reads the mods to combine ([{source, picks}], in order: a later one wins where two differ), as a job: what
        each leaves out and the clashes between them (combine.clashes), grouped by the Index item they belong to,
        each with every mod's version and the one that wins by default. Each patch's audio is decoded into the cache
        (CACHE_DIR/combine/<digest>) and what was read is kept, so another order or other winners read nothing
        again."""
        self.require_game()
        mods = self._combine_list(mods)
        self._combine_busy(("combine", "combine_read"), tr("The mods are being read or combined already"))

        def run(job):
            read = self._combine_gather(job, mods)
            job.step(tr("Comparing the mods"))
            effects, found, _ = self._combine_clashes(read)
            job.say(ntr("{n} clash", "{n} clashes", len(found)).format(n=len(found)))
            return self._combine_result(read, effects, found)
        return self._start("combine_read", run, title=ntr("{n} mod", "{n} mods", len(mods)).format(n=len(mods)))

    def combine(self, mods, winners=None, name="", folder="", every_bank=False, remember=True):
        """Combines the mods ([{source, picks}], in order) into one, as a job: a project in a temp folder (gone after),
        with a new id, Audiodiver's icon and a description that lists the mods and their options, built into an HD2
        Arsenal ZIP, the only thing left in the combine folder (`<name>.zip`, `<name> 2.zip` beside an earlier one).
        winners: {clash id: the mod that wins it}; a clash not named goes to the last mod with a version. Takes and
        layers of every mod go in, and their files besides audio as they were (of two with one id, the later mod's).
        every_bank: the sounds go into every bank that has them (build.reach). remember: as for repatch."""
        from . import combine as cb
        from .arsenal import name_problem
        import tempfile
        from .build import BuildError, build
        from .game import in_game_folder
        self.require_game()
        mods = self._combine_list(mods)
        name = str(name or "").strip() or "Combined mods"  # English: mod managers take ASCII names only
        if problem := name_problem(name):
            raise EditorError(problem)
        root = Path(folder) if given(folder) else self._combine_root()
        if not root.is_absolute():
            raise EditorError(tr("Choose where combined mods go (a full path)"))
        if in_game_folder(root, self.ix.game.data):
            raise EditorError(tr("{folder} is inside the game folder, and Audiodiver never writes there").format(
                folder=root))
        if not isinstance(every_bank, bool):
            raise EditorError("Every bank is on or off")
        if winners is not None and not isinstance(winners, dict):
            raise EditorError("The winners are pairs of a clash and a mod")
        chosen = {str(k): v for k, v in (winners or {}).items()}
        self._combine_busy(("build", "repatch", "combine", "combine_read"),
                           tr("Wait until the running build, repatch or combine is done"))
        if given(folder) and remember:
            save_settings(combine_folder=str(root))

        def copy_in(pt, clips, into: Path) -> dict:
            """The WAVs of these clips copied from the cache into the project: {clip: its copy}."""
            out = {}
            for clip in sorted(clips):
                src = pt.files.get(clip)
                if src is None or not src.is_file():
                    continue
                to = into / f"{clip}.wav"
                if not to.exists():
                    to.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, to)
                out[clip] = to
            return out

        def run(job):
            read = self._combine_gather(job, mods)
            effects, found, follows = self._combine_clashes(read)
            won = cb.winners(found, chosen)
            clips, own, settings, by = cb.outcome(effects, found, follows, won)
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise EditorError(tr("Can't make the folder {folder}: {why}").format(folder=root,
                                                                                    why=os_error(e))) from None
            stats = [{"name": m["name"], "imported": 0, "added": 0,
                      "settings": sum(i in ms for ms in by.values()),
                      "stale": len(set().union(*(pt.stale for *_, pt in m["parts"]))),
                      "older": len(set().union(*(pt.older for *_, pt in m["parts"]))), "left": m["left"]}
                     for i, m in enumerate(read)]
            with tempfile.TemporaryDirectory(prefix="audiodiver-combine-", ignore_cleanup_errors=True) as tmp:
                home = Path(tmp) / "project"
                p = Project(name=name, path=home / "combined.audi", library=[], every_bank=every_bank,
                            description=cb.description([(m["name"], m["chosen"]) for m in read]))
                job.step(tr("Putting the mods together"))
                with self.lock:
                    for i, m in enumerate(read):
                        mine = {}  # this mod's additions (_take_in): another mod's with the same ids go in beside them
                        for k, (key, digest, pt) in enumerate(m["parts"]):
                            if pt.error:
                                continue
                            wins = {sid for sid, at in clips.items() if at == (i, k)}
                            own_here = [o for o in pt.own if own.get(o[0]) == (i, k)]
                            local = copy_in(pt, wins | {t[2] for t in pt.takes} | {o[1] for o in own_here},
                                            home / "audio" / "imported" / f"{PurePosixPath(key).name.split('.')[0]}-{digest}")
                            for sid in sorted(wins & set(local)):
                                self._set(p, sid, str(local[sid]), label=f"{m['name']} {sid}")
                                stats[i]["imported"] += 1
                            for seg, (cues, seg_clips) in pt.cues.items():  # where all of its new audio won
                                if seg_clips and all(clips.get(s) == (i, k) for s in seg_clips):
                                    self._put_cues(p, seg, cues)
                            got = SimpleNamespace(layers=pt.layers, takes=pt.takes, own=own_here)
                            stats[i]["added"] += self._take_in(p, got, local, mine, tag=m["name"])
                            p.imported_banks = sorted(set(p.imported_banks) | pt.banks)  # where its sounds go
                            p.curves_off |= pt.curves_off
                            p.curves.update(pt.curves)
                            p.radio_off |= pt.radio_off
                            p.radio_quieter |= pt.radio_quieter
                    p.settings = settings
                    self._tidy(p)
                    self._tidy_cues(p)
                    self._cover(p)
                    if not p.replacements and not p.settings and not p.curves and not p.curves_off and not p.radio_off:
                        raise EditorError(tr("None of the mods has audio or settings that Audiodiver can bring in"))

                carried, owner, lost = {}, {}, [0] * len(read)  # {(type, id): file}, the mod it is from, lost to later ones
                for i, m in enumerate(read):
                    f = self._scan(m["source"])
                    try:
                        files = self._carried([f.place(key, Path(tmp) / "in" / f"{i}-{k}")
                                               for k, (key, *_) in enumerate(m["parts"])])
                    except EditorError as e:
                        raise EditorError(f"{m['name']}: {e}") from None
                    for c in files:
                        if owner.get((c.tid, c.fid), i) != i:
                            lost[owner[(c.tid, c.fid)]] += 1
                        carried[(c.tid, c.fid)], owner[(c.tid, c.fid)] = c, i
                for i in range(len(read)):
                    stats[i]["others"] = self._carried_lines([c for key, c in carried.items() if owner[key] == i])
                    if lost[i]:
                        stats[i]["left"] = [*stats[i]["left"], ntr("{n} file besides audio that a later mod replaces",
                                                                   "{n} files besides audio that a later mod replaces",
                                                                   lost[i]).format(n=lost[i])]

                def progress(doing, done=None, total=None):
                    if total:
                        job.total = total
                    job.step(doing, done)

                def say(line):  # the build's last line names its ZIP in the temp folder: said below for the copy
                    if not line.startswith(tmp):
                        job.say(line)
                try:
                    made = build(p, self.ix, Path(tmp) / "out", log=say, step=progress, listed=self._listed_banks(p),
                                 carried=list(carried.values()))
                except BuildError as e:
                    raise EditorError(str(e)) from None
                n = 1
                while (zip_path := root / (f"{name}.zip" if n == 1 else f"{name} {n}.zip")).exists():
                    n += 1
                partial = zip_path.with_name(f".{zip_path.name}.partial")  # the ZIP shows up whole or not at all
                try:
                    shutil.copyfile(made, partial)
                    os.replace(partial, zip_path)
                except OSError as e:
                    raise EditorError(tr("Can't write the ZIP into {folder}: {why}").format(folder=root,
                                                                                           why=os_error(e))) from None
                finally:
                    partial.unlink(missing_ok=True)
            job.say(tr("{path} ({mb} MB)").format(path=zip_path, mb=f"{zip_path.stat().st_size / 1e6:.1f}"))
            return {"name": name, "zip": str(zip_path), "mb": round(zip_path.stat().st_size / 1e6, 1), "mods": stats}
        return self._start("combine", run, title=name)

    def _take_in(self, p: Project, got, files: dict, mine: dict | None = None, tag=None) -> int:
        """Puts what a patch adds (addition.from_patch) into the project, each with its decoded audio (files: {clip:
        wav}): under the patch's own ids where they are free, else new ones. An addition the project has already
        (the same patch imported again) takes the new audio. mine: {(kind, the patch's id): the addition it became}
        for one mod's patches (Combine), so only that mod's own additions are matched; another mod's take or layer
        with the same id goes in beside it, under new ids. A clip of its own is one per Sound, whoever's it is. tag:
        the mod's name, which starts the slots' labels (Combine); without one they say "imported". Returns how many
        slots it added or changed."""
        from .addition import new_id
        taken = set(self.ix.taken) | p.made_ids() | {r.target for r in p.replacements}

        def free(i):
            if i in taken:
                i = new_id(taken)
            taken.add(i)
            return i

        def find(kind, i):
            if mine is not None:
                return mine.get((kind, i))
            return next((a for a in p.additions if a.kind == kind and (a.container if kind == "layer" else a.sound) == i),
                        None)

        def add(kind, i, a):
            p.additions.append(a)
            if mine is not None:
                mine[(kind, i)] = a
            return a

        def give(source, clip, label, gain=0.0):
            self._set(p, source, str(files[clip]), label=label)
            if gain:
                self._replacement(p, source).gain_db = max(GAIN_DB[0], min(GAIN_DB[1], gain))

        n, layers = 0, {}
        for lay, beside, gain in got.layers:
            have = find("layer", lay) or add("layer", lay, Addition("layer", container=free(lay), beside=beside))
            layers[lay] = (have.container, gain)
        for container, sound, clip, _wem in got.takes:
            if clip not in files:
                continue
            to, gain = layers.get(container, (container, 0.0))
            have = find("take", sound) or add("take", sound, Addition("take", container=to, sound=free(sound),
                                                                      source=free(clip)))
            give(have.source, clip, tr("imported take {id}").format(id=clip) if tag is None
                 else tr("{mod} take {id}").format(mod=tag, id=clip), gain)
            n += 1
        for sound, clip, _wem in got.own:
            if clip not in files:
                continue
            have = next((a for a in p.additions if a.kind == "own" and a.sound == sound), None)
            if not have:
                have = Addition("own", sound=sound, source=free(clip))
                p.additions.append(have)
            give(have.source, clip, tr("imported {id}").format(id=clip) if tag is None else f"{tag} {clip}")
            n += 1
        return n

    # --- export and play-through (render.py)
    def _mine(self) -> dict:
        """{source id: render.Mine} of the open project's replacements whose audio is there."""
        from .render import Mine
        p = self._need_project()
        return {sid: Mine(p.heard_path(r), r.gain_db, r.fit_timing) for sid, r in self._sources().items()
                if p.audio_path(r).exists()}

    def _renderer(self, cue_id, side):
        """A renderer for the game's own music ("game") or the music as the open project changes it ("mine"): its
        new audio and cue points, and the order and level the Soundtrack gives the piece (a piece that plays another
        renders that one)."""
        from . import soundtrack as st
        from .render import Renderer
        self.require_game()
        cue = self.catalog.cm.cues.get(int(cue_id)) if str(cue_id).isdigit() else None
        if not cue:
            raise EditorError(tr("{id} is not a piece of music. Only music has segments to mix and play "
                                 "through.").format(id=cue_id))
        mine, overrides, levels, originals = {}, {}, {}, {}
        if side == "mine":
            p = self._need_project()
            piece = p.soundtrack.get(cue["id"])
            if piece and piece.mode == "silent":
                raise EditorError(tr("This piece is set to Silent, so it plays nothing"))
            if piece and piece.mode == "same" and piece.follows in self.catalog.cm.cues:
                cue = self.catalog.cm.cues[piece.follows]
                piece = p.soundtrack.get(cue["id"])
            if piece and cue.get("playlist"):
                try:
                    new = st.tree(self._music(), cue["id"], piece)
                except ValueError:
                    new = None
                if new is not None:
                    cue = {**cue, "playlist": st.as_dict(new)}
            mine, overrides = self._mine(), p.segment_overrides
            levels = st.levels(self._music(), p.soundtrack) if p.soundtrack else {}
            originals = {self._target(t): db for t, db in p.gains.items()}
        return Renderer(cue, self.vanilla_wav, mine, overrides, levels, originals)

    def _variant_name(self, group, value) -> str:
        return self.catalog.variant(group, value).split(": ", 1)[-1]

    def export_options(self, cue_id):
        """What the export dialog offers for a cue: whether it is music (segments to mix, a whole cue to play
        through; a bank's sounds export one by one), its switch groups and whether its order is random in game."""
        if not str(cue_id).isdigit():
            self.cue(cue_id)  # EditorError for one that isn't there
            return {"music": False, "groups": [], "random": False, "playlist": False, "segments": 0}
        r = self._renderer(cue_id, "game")
        cat = self.catalog
        groups = [{"group": str(g), "name": cat.groups.get(cat.name(g)) or cat.name(g),
                   "values": [{"value": str(v), "name": self._variant_name(g, v)} for v in vals]}
                  for g, vals in r.switch_groups().items() if vals]
        return {"music": True, "groups": groups, "random": r.has_random(), "playlist": bool(r.cue.get("playlist")),
                "segments": len(r.segments)}

    def play_through(self, cue_id, side="game", variants=None, loops=1, fight=None):
        """Renders the whole cue to a preview file. Returns its path, its length and its marks: where each segment
        starts and ends, by name, and where each of its clips plays (render.Renderer.layout). fight ({"ms", "state"})
        renders one fight as the game plays it instead: from where the music starts, for about ms, with step groups
        and random picks going on from state (soundtrack.fight); the answer's "state" is for the next fight."""
        from . import render
        r = self._renderer(cue_id, side)
        names = {}
        for s in self.catalog.cue(r.cue["id"])["segments_detail"]:
            names.setdefault(s["segment"], s["name"])
        state = None
        try:
            v = choices(variants)
            loops = loop_count(loops)
            order = None
            if fight is not None:
                order, state = self._fight(r, side, fight)
            # random groups and random tracks pick anew each time, as in game (a fight picks its own)
            import random
            layout = r.layout(v, loops, order, random.Random() if order is None else None)
            out = CACHE_DIR / "render" / f"{cue_id}-{side}.wav"
            render.write(out, r.stream(v, int(loops), layout), "preview")
        except (render.RenderError, subprocess.CalledProcessError) as e:
            raise EditorError(str(e)) from None
        marks = layout[3]
        for m in marks:
            m["name"] = names.get(m["segment"], "")
        return {"path": str(out), "duration_ms": round(layout[2], 1), "marks": marks, "random": r.has_random(),
                **({"state": state} if state is not None else {})}

    def _fight(self, r, side, fight):
        """(segments, state) of one fight of the renderer's cue (play_through's fight)."""
        from . import music, soundtrack as st
        if not isinstance(fight, dict):
            raise EditorError("A fight is {ms, state}")
        objs = self._music()
        pid = r.cue["id"]
        pl = objs.get(pid)
        if not isinstance(pl, music.MusicPlaylist):
            raise EditorError("Only a playlist plays a fight")
        root = pl.root
        if side == "mine" and (piece := self._need_project().soundtrack.get(pid)):
            try:
                root = st.tree(objs, pid, piece) or root
            except ValueError:
                pass
        entry = st.entry_item(objs, pid)
        if entry and not st.path_to(root, entry):
            entry = 0  # gone from this tree: the music starts at its top
        state = fight.get("state")
        state = {k: {str(i): int(n) for i, n in v.items() if isinstance(n, int)} for k, v in state.items()
                 if k in ("step", "last") and isinstance(v, dict)} if isinstance(state, dict) else {}
        try:
            ms = max(10_000.0, min(600_000.0, float(fight.get("ms", 150_000))))
        except (TypeError, ValueError):
            raise EditorError("A fight's length is in milliseconds") from None

        def length(seg):
            p = r.plan(seg)
            return p.exit_ms - p.entry_ms
        return st.fight(root, entry, state, ms, length), state

    # --- the Soundtrack (soundtrack.py): how each piece of music plays
    def _music(self):
        """The game's music objects (cuemap.load_music), read once for each game version."""
        from . import cuemap
        self.require_game()
        cached = self._music_objs
        if cached is None or cached[0] is not self.ix:
            cached = self._music_objs = (self.ix, cuemap.load_music(self.ix)[0])
        return cached[1]

    def _playlist(self, cue_id) -> int:
        """The playlist a cue id names, checked."""
        from . import music
        try:
            pid = int(cue_id)
        except (TypeError, ValueError, OverflowError):
            raise EditorError(f"{cue_id!r} isn't a piece of music") from None
        if not isinstance(self._music().get(pid), music.MusicPlaylist):
            raise EditorError(tr("Only a playlist has an order to change"))
        return pid

    def playlist_map(self, cue_id):
        """How a piece of music plays: its playlist's tree (soundtrack.as_dict), the item the music starts on, the tree
        as the open project plays it ("mine", or None while that is the game's), the segments a song fills in order,
        the openings, which it doesn't, each segment's name, and the piece as the project sets it."""
        from . import soundtrack as st
        objs = self._music()
        pid = self._playlist(cue_id)
        root = objs[pid].root
        names = {}
        for s in self.catalog.cue(pid)["segments_detail"]:
            names.setdefault(s["segment"], {"name": s["name"], "ms": round((s["exit_ms"] if s["exit_ms"] is not None
                                                                           else s["duration_ms"]) - (s["entry_ms"] or 0), 1)})
        piece = self.project.soundtrack.get(pid) if self.project else None
        try:
            mine = st.tree(objs, pid, piece)
        except ValueError:
            mine = None
        entry = st.entry_item(objs, pid)
        return {"cue": str(pid), "tree": st.as_dict(root), "mine": st.as_dict(mine) if mine is not None else None,
                "entry": str(entry), "song": [str(s) for s in st.song_segments(root, entry)],
                "openings": [str(s) for s in st.opening_segments(root, entry)], "segments": names,
                "piece": piece.to_json() if piece else {"mode": "original"}}

    def _check_piece(self, pid, d):
        """A piece as the window sends it (Piece.to_json), checked against the game's playlist."""
        from . import music, soundtrack as st
        objs = self._music()
        try:
            piece = st.Piece.from_json(d, GAIN_DB)
        except (TypeError, ValueError, OverflowError) as e:
            raise EditorError(f"Can't set that piece: {e}") from None
        pl = objs[pid]
        if bad := [s for s in piece.segments if s not in set(pl.segments())]:
            raise EditorError(tr("Segments {ids} aren't in this piece of music").format(ids=bad[:3]))
        if bad := [i for i in piece.left_out if i not in st.items(pl.root)]:
            raise EditorError(tr("Items {ids} aren't in this piece of music").format(ids=bad[:3]))
        if piece.mode == "same" and (piece.follows == pid or not isinstance(objs.get(piece.follows), music.MusicPlaylist)):
            raise EditorError(tr("Same song needs another piece of music to follow"))
        try:
            st.tree(objs, pid, piece)
        except ValueError as e:
            try:
                name = self.catalog.cue(pid)["name"]
            except KeyError:
                name = str(pid)
            raise EditorError(f"{name}: {e}") from None
        return piece

    def soundtrack_set(self, pieces, label="soundtrack"):
        """Sets how pieces of music play ({cue id: a piece as Piece.to_json, or None for the game's own}), as one
        undo step (a template sets many at once)."""
        if not isinstance(pieces, dict) or not pieces:
            raise EditorError(tr("Choose the pieces of music to set"))
        self._need_project()
        checked = {}
        for k, d in pieces.items():
            pid = self._playlist(k)
            checked[pid] = None if d is None else self._check_piece(pid, d)

        def apply(p):
            for pid, piece in checked.items():
                if piece is None or piece.plain():
                    p.soundtrack.pop(pid, None)
                else:
                    p.soundtrack[pid] = piece
        return self._edit(str(label)[:60] or "soundtrack", apply)

    @staticmethod
    def _has_work(p: Project) -> bool:
        """Whether a build would change anything."""
        return bool(p.replacements or p.gains or p.filters or p.texts or p.soundtrack or p.curves_off or p.curves or p.radio_off
                    or any(not o.empty() for g in p.groups for o in g.options))

    def _segment_slots(self, pid):
        """{segment id: [(slot, variant)]} of a playlist: the slots that can take audio, layer by layer. A slot's
        variant is the switch value it plays at ("" for one that always plays)."""
        out = {}
        for s in self.catalog.cue(pid)["segments_detail"]:
            if s["segment"] not in out:
                out[s["segment"]] = [(int(sl["source"]), sl["variant"]) for st in s["stems"] for sl in st["slots"]
                                     if not sl["unused"] and not sl["locked"] and not sl.get("absent")]
        return out

    def _whole_segments(self, p, pid, segments, files):
        """Puts files[i] into segments[i], whole: into the first layer that plays at each switch value (low and high
        intensity in the Extraction music), with the timing fitted to the file, and silence into the other layers
        (keeping their timing). So the file plays alone, whatever the switch."""
        slots = self._segment_slots(pid)
        for seg, f in zip(segments, files):
            first = {}
            for sid, variant in slots.get(str(seg), []):
                first.setdefault(variant, sid)
            whole = set(first.values())
            for sid in whole:
                self._set(p, sid, f)
                self._replacement(p, sid).fit_timing = True
            for sid in {sid for sid, _ in slots.get(str(seg), [])} - whole:
                r = self._replacement(p, sid)
                if not r:
                    r = Replacement(target=sid, audio="")
                    p.replacements.append(r)
                r.audio, r.label, r.silence, r.gain_db, r.fit_timing = "", "", True, 0.0, False

    def _song_of(self, p, pid, seg):
        """The song a segment holds (as _whole_segments puts it): a copy of its first slot's replacement, or None."""
        for sid, _ in self._segment_slots(pid).get(str(seg), [])[:1]:
            r = self._replacement(p, sid)
            if r and not r.silence and r.audio:
                return copy.copy(r)
        return None

    def _put_song(self, p, pid, seg, song):
        """A song into a segment whole, as _whole_segments puts a file: the audio, label and Make-Up Gain of `song`
        (a Replacement) on the first layer at each switch value, silence on the other layers."""
        slots = self._segment_slots(pid).get(str(seg), [])
        first = {}
        for sid, variant in slots:
            first.setdefault(variant, sid)
        whole = set(first.values())
        for sid, _ in slots:
            r = self._replacement(p, sid)
            if not r:
                r = Replacement(target=sid, audio="")
                p.replacements.append(r)
            if sid in whole:
                r.audio, r.label, r.silence, r.gain_db, r.fit_timing = song.audio, song.label, False, song.gain_db, True
                r.fade_in_ms, r.fade_out_ms = song.fade_in_ms, song.fade_out_ms
                r.start_ms, r.end_ms, r.delay_ms = song.start_ms, song.end_ms, song.delay_ms
            else:
                r.audio, r.label, r.silence, r.gain_db, r.fit_timing = "", "", True, 0.0, False

    def _clear_song(self, p, pid, seg):
        """Takes what a song put into a segment off its slots (the song and the silence on the other layers)."""
        sids = {sid for sid, _ in self._segment_slots(pid).get(str(seg), [])}
        p.replacements = [r for r in p.replacements if self._target(r.target) not in sids]

    def _songs_of(self, p, pid):
        """The segments the piece's song or playlist fills now (to clear what a new one leaves out)."""
        old = p.soundtrack.get(pid)
        return set(old.segments) if old and old.mode in ("song", "tracks") else set()

    def playlist_set(self, cue_id, places, shuffle=None, resume=None):
        """A piece of music's songs place by place, as one undo step (the Soundtrack's Playlist). `places` lists the
        places for songs in play order (soundtrack.song_segments: a segment each), each None (empty), {"file": a
        full path} (a new song) or {"keep": i} (the song at place i now). The piece plays the filled places in that
        order, shuffled with shuffle, going on with the next song at each start with resume (None keeps either as
        it was). A place the playlist leaves empty loses the song it had."""
        from . import soundtrack as st
        p = self._need_project()
        pid = self._playlist(cue_id)
        objs = self._music()
        order = st.song_segments(objs[pid].root, st.entry_item(objs, pid))
        if not isinstance(places, list) or len(places) > len(order):
            raise EditorError(ntr("This music has {n} place for songs", "This music has {n} places for songs",
                                  len(order)).format(n=len(order)))
        listed = self._songs_of(p, pid) if (old := p.soundtrack.get(pid)) and old.mode == "tracks" else set()
        now = [self._song_of(p, pid, seg) if seg in listed else None for seg in order]
        songs = []
        for x in places + [None] * (len(order) - len(places)):
            if x is None:
                songs.append(None)
            elif isinstance(x, dict) and "file" in x:
                songs.append(Replacement(target=0, audio=self._relative(p, x["file"]), label=Path(str(x["file"])).stem))
            elif isinstance(x, dict) and type(k := x.get("keep")) is int and 0 <= k < len(order) and now[k]:
                songs.append(now[k])
            else:
                raise EditorError("A place for a song is empty, a new file or one of the songs there now")
        keep = old if old and old.mode == "tracks" else st.Piece("tracks")
        piece = st.Piece("tracks", [seg for seg, s in zip(order, songs) if s],
                         shuffle=keep.shuffle if shuffle is None else shuffle is True,
                         resume=keep.resume if resume is None else resume is True, gain_db=old.gain_db if old else 0.0)
        cleared = self._songs_of(p, pid) - set(piece.segments)  # a song or another playlist before: what it filled

        def apply(p):
            for seg in cleared:
                self._clear_song(p, pid, seg)
            for seg, song in zip(order, songs):
                if song:
                    self._put_song(p, pid, seg, song)
            p.soundtrack[pid] = piece
        return self._edit("playlist", apply)

    def segments_set(self, cue_id, files):
        """Audio for the segments that One Song and Playlist leave free, as one undo step. `files` maps each segment to
        a full path, or to None to take the audio out. An opening keeps its place, so only its audio changes. In One
        Song, a segment after the pieces joins the song and plays after them, in play order (Piece.added)."""
        from . import soundtrack as st
        p = self._need_project()
        pid = self._playlist(cue_id)
        objs = self._music()
        root, entry = objs[pid].root, st.entry_item(objs, pid)
        places = st.song_segments(root, entry)
        old = p.soundtrack.get(pid)
        song = old if old and old.mode == "song" and old.segments else None
        free = set(st.opening_segments(root, entry))
        if song:
            free |= (set(places) - set(song.segments)) | set(song.added)
        if not isinstance(files, dict) or not files:
            raise EditorError(tr("Choose the songs"))
        try:
            plan = {int(seg): f for seg, f in files.items()}
        except (TypeError, ValueError, OverflowError):
            raise EditorError("A segment is a number") from None
        if bad := [seg for seg in plan if seg not in free]:
            raise EditorError(tr("Segments {ids} aren't in this piece of music").format(ids=bad[:3]))
        for f in plan.values():
            if f is not None:
                self._relative(p, str(f))
        piece = None
        if song:
            on = lambda s: plan[s] is not None if s in plan else s in song.added
            added = [s for s in places if on(s)]
            piece = self._check_piece(pid, {**song.to_json(), "added": [str(s) for s in added],
                                            "segments": [str(s) for s in [*(s for s in song.segments if s not in song.added), *added]]})

        def apply(p):
            for seg, f in plan.items():
                if f is None:
                    self._clear_song(p, pid, seg)
                else:
                    self._whole_segments(p, pid, [seg], [str(f)])
            if piece:
                p.soundtrack[pid] = piece
        return self._edit("segment audio", apply)

    def soundtrack_copy(self, cue_id, to):
        """Sets other pieces of music as this one is set, as one undo step: the same mode, options and level, and for
        a song or a playlist the same audio, place by place, as far as each one has places. `to` maps each piece to
        set ({cue id: the piece it follows, for Same song; else None}). Answers the project, and in "short" the
        pieces with too few places for every song or piece of the song."""
        from . import soundtrack as st
        p = self._need_project()
        pid = self._playlist(cue_id)
        objs = self._music()
        src = p.soundtrack.get(pid)
        if not src or src.mode == "original":
            raise EditorError(tr("Set this music to another mode first"))
        if not isinstance(to, dict) or not to:
            raise EditorError(tr("Choose the music to set"))
        mine = st.song_segments(objs[pid].root, st.entry_item(objs, pid))
        held = {seg: self._song_of(p, pid, seg) for seg in src.segments}
        plans, short = {}, []
        for k, follows in to.items():
            added = []
            tid = self._playlist(k)
            if tid == pid:
                continue
            order = st.song_segments(objs[tid].root, st.entry_item(objs, tid))
            if src.mode == "song":  # the pieces in order, from the first place on
                songs = [held[s] for s in src.segments][:len(order)]
                fill = list(zip(order, songs))
                added = [seg for seg, s in zip(order, src.segments) if s in src.added]
            elif src.mode == "tracks":  # each song at the place it has here
                at = {s: i for i, s in enumerate(mine)}
                fill = [(order[at[s]], held[s]) for s in src.segments if at.get(s, len(order)) < len(order)]
            else:
                fill = []
            if len(fill) < len(src.segments):
                short.append(str(tid))
            fill = [(seg, song) for seg, song in fill if song]
            d = {"mode": src.mode, "gain_db": src.gain_db, "shuffle": src.shuffle, "resume": src.resume,
                 "song": src.song, "segments": [str(seg) for seg, _ in fill], "added": [str(s) for s in added]}
            if src.mode == "same":
                if follows is None:
                    continue
                d["follows"] = str(follows)
            plans[tid] = (self._check_piece(tid, d), fill)
        if not plans:
            raise EditorError(tr("No other music to set"))

        def apply(p):
            for tid, (piece, fill) in plans.items():
                for seg in self._songs_of(p, tid) - set(piece.segments):
                    self._clear_song(p, tid, seg)
                for seg, song in fill:
                    self._put_song(p, tid, seg, song)
                p.soundtrack[tid] = piece
        state = self._edit("soundtrack", apply)
        return {**state, "short": short}

    def song_fill(self, cue_id, audio_path, bounds_ms, segments=None):
        """A song for a piece of music, as one undo step: cut at bounds_ms, one piece per segment (segments: those
        the song fills, in order; the piece's song segments by default), each into its segment whole
        (_whole_segments). The piece then plays the song from its first segment every time the music starts. The
        segments an earlier song or playlist filled that this one doesn't lose that audio, but for a file set on its
        own after the pieces (Piece.added), which stays unless a new piece lands on it."""
        from . import audio, soundtrack as st
        pid = self._playlist(cue_id)
        old = self._need_project().soundtrack.get(pid)
        objs = self._music()
        order = [int(s) for s in segments] if segments else st.song_segments(objs[pid].root, st.entry_item(objs, pid))
        rel = self._relative(self.project, audio_path)
        if not isinstance(bounds_ms, list):
            raise EditorError("The cut points are a list of milliseconds")
        if len(bounds_ms) - 1 > len(order):
            raise EditorError(ntr("This music has {n} segment for a song, so cut it into {n} piece at most",
                                  "This music has {n} segments for a song, so cut it into {n} pieces at most",
                                  len(order)).format(n=len(order)))
        try:
            pieces = audio.slice_song(Path(audio_path), bounds_ms, self._slice_dir(audio_path))
        except ValueError as e:
            raise EditorError(str(e)) from None
        except OSError as e:
            raise EditorError(os_error(e)) from None
        song = order[:len(pieces)]
        added = [s for s in (old.added if old and old.mode == "song" else ()) if s not in song]
        piece = self._check_piece(pid, {"mode": "song", "segments": [str(s) for s in [*song, *added]], "song": rel,
                                        "added": [str(s) for s in added]})

        def apply(p):
            for seg in self._songs_of(p, pid) - {*song, *added}:
                self._clear_song(p, pid, seg)
            self._whole_segments(p, pid, song, [str(f) for f in pieces])
            piece.gain_db = p.soundtrack[pid].gain_db if pid in p.soundtrack else 0.0
            p.soundtrack[pid] = piece
        return self._edit("song", apply)

    def tracks_fill(self, cue_id, files, shuffle=False, segments=None):
        """Whole songs for a piece of music, as one undo step: each file into a segment of its own, whole
        (_whole_segments), in file-name order; the piece plays them in that order, or in a random order (shuffle)."""
        from . import soundtrack as st
        from .audio import natural
        self._need_project()
        pid = self._playlist(cue_id)
        objs = self._music()
        if not isinstance(files, list) or not files:
            raise EditorError(tr("Choose the songs"))
        files = sorted((str(f) for f in files), key=natural)
        for f in files:
            self._relative(self.project, f)
        order = [int(s) for s in segments] if segments else st.song_segments(objs[pid].root, st.entry_item(objs, pid))
        if len(files) > len(order):
            raise EditorError(ntr("This music has {n} segment for songs, so choose {n} song at most",
                                  "This music has {n} segments for songs, so choose {n} songs at most",
                                  len(order)).format(n=len(order)))
        chosen = order[:len(files)]
        piece = self._check_piece(pid, {"mode": "tracks", "segments": [str(s) for s in chosen], "shuffle": shuffle is True})

        def apply(p):
            for seg in self._songs_of(p, pid) - set(chosen):
                self._clear_song(p, pid, seg)
            self._whole_segments(p, pid, chosen, files)
            piece.gain_db = p.soundtrack[pid].gain_db if pid in p.soundtrack else 0.0
            p.soundtrack[pid] = piece
        return self._edit("playlist", apply)

    def export(self, cue_id, folder, what="segments", whose="game", fmt="wav", sources=None, variants=None,
               all_variants=False, loops=1, tails=True, title=None, names="full", fight_ms=None):
        """Exports a cue's audio to folder as a background job: export_list with this one entry, written straight
        into folder. what: "slots" (each slot's own audio), "segments" (each segment as the game mixes it), "cue"
        (the whole cue played through) or "fight" (one fight as the game plays it). whose: "game", "mod" (as the
        mod plays it) or "both". sources limits slots and segments to those slots."""
        return self.export_list([{"cue": cue_id, "sources": sources or [], "name": title, "what": what, "whose": whose,
                                  "variants": variants, "all_variants": all_variants, "loops": loops, "tails": tails,
                                  "fight_ms": fight_ms}], folder, fmt=fmt, apart=False, names=names)

    # --- the in-app tutorials (tutorial.py)
    def tutorial_audio(self, kind):
        """A file of audio a tutorial puts in slots (tutorial.KINDS), made in the open project's folder
        (audio/tutorial/<kind>.wav, once) so the project keeps it like any other file. Returns its path."""
        from . import tutorial
        p = self._need_project()
        if kind not in tutorial.KINDS:
            raise EditorError("Unknown tutorial audio")
        out = p.path.parent / "audio" / "tutorial" / f"{kind}.wav"
        if not out.is_file():
            try:
                tutorial.write(out, kind)
            except OSError as e:
                raise EditorError(tr("Can't write {file}: {why}").format(file=out.name, why=os_error(e))) from None
        return str(out)

    # --- the game's text (strings.py): subtitles and every other line, in each language
    def _texts(self):
        from . import strings
        self.require_game()
        if self.texts is None:
            self.texts = strings.Texts(self.ix.game)
        return self.texts

    def text_languages(self):
        """The languages the game's text comes in: [{code, name}], US English first."""
        from . import strings
        return [{"code": c, "name": strings.LANGUAGES.get(c, c)} for c in self._texts().languages()]

    def text_search(self, language, query="", mine=False, limit=300, ids=None):
        """Lines of the game's text in a language that have every word of query in them (or that are the id typed);
        mine: only the ones the open project changes; ids: only these lines (a voice line's subtitle and those with
        its words), in that order, whatever the query. Subtitles come first. {results, total}: results stop at limit."""
        from . import strings
        tx = self._texts()
        edits = {(t.table, t.id): t for t in (self.project.texts if self.project else [])}
        words = str(query or "").lower().split()
        try:
            limit = max(0, min(5000, int(limit)))
            only = None if ids is None else {int(i): k for k, i in enumerate(ids)}
        except (TypeError, ValueError, OverflowError):
            raise EditorError("The number of lines to show is a whole number") from None
        out, total = [], 0
        tables = sorted(tx.tables(language), key=lambda ft: tx.kind(ft[0]) != "subtitles")
        for fid, t in tables:
            kind = tx.kind(fid)
            for sid, text in t.texts.items():
                e = edits.get((fid, sid))
                if mine and not e:
                    continue
                if only is not None:
                    if sid not in only:
                        continue
                elif words and not (str(sid) == words[0] and len(words) == 1):
                    hay = f"{strings.plain(text)} {strings.plain(e.text) if e else ''}".lower()
                    if not all(w in hay for w in words):
                        continue
                elif not words and not mine:
                    continue
                total += 1
                if len(out) < limit:
                    out.append({"table": str(fid), "id": sid, "kind": kind, "text": text,
                                **({"yours": e.text, "was": e.was} if e else {})})
        if only is not None:
            out.sort(key=lambda r: only[r["id"]])
        return {"results": out, "total": total}

    def _text_sort(self) -> dict:
        from . import textsort
        tx = self._texts()
        if not hasattr(tx, "sorted"):
            tx.sorted = textsort.classify(tx, self.lib)
        return tx.sorted

    def _text_lines(self, language) -> dict[int, tuple[int, str]]:
        """{line id: (table, the game's text)} in a language."""
        return {i: (fid, text) for fid, t in self._texts().tables(str(language)) for i, text in t.texts.items()}

    def text_lines(self, language, query="", reference=None):
        """The lines of a language with every word of query in them (none: all of them), each with where it belongs,
        and the categories they fall in: {groups, lines}. reference: another language, whose words come as `ref`."""
        from . import strings, textsort
        tx, where = self._texts(), self._text_sort()
        edits = {(t.table, t.id): t for t in (self.project.texts if self.project else [])}
        words = str(query or "").lower().split()
        other = self._text_lines(reference) if reference else {}
        out = []
        for fid, t in tx.tables(str(language)):
            kind = tx.kind(fid)
            for i, text in t.texts.items():
                if words and not (len(words) == 1 and str(i) == words[0]):
                    e = edits.get((fid, i))
                    hay = f"{strings.plain(text)} {strings.plain(e.text) if e else ''}".lower()
                    if not all(w in hay for w in words):
                        continue
                cat, sec, _ = where.get(i, ("other", "sentences", None))
                out.append({"table": str(fid), "id": i, "kind": kind, "cat": cat, "sec": sec, "text": text,
                            **({"ref": other[i][1]} if i in other else {})})
        return {"groups": textsort.tree(out, self.lib), "lines": out}

    def text_export(self, path, language, ids=None, reference=None):
        """Writes lines of a language (ids: only these; none: all) to a .csv or .json file, with the project's new
        text where it has some: a way to translate or check them outside the app, and text_import brings them back."""
        from . import textsort
        if not given(path):
            raise EditorError(tr("Choose a file to export to"))
        path, where = Path(path), self._text_sort()
        lines = self._text_lines(language)
        other = self._text_lines(reference) if reference else {}
        edits = {(t.table, t.id): t.text for t in (self.project.texts if self.project else [])}
        names = {c: tr(n) for c, n in textsort.CATEGORIES.items()}
        chosen = [int(i) for i in ids] if ids is not None else list(lines)
        rows = []
        for i in chosen:
            if i not in lines:
                continue
            fid, text = lines[i]
            cat, _, home = where.get(i, ("other", "sentences", None))
            rows.append({"Language": language, "ID": i, "Table": fid, "Category": names[cat],
                         "Speaker": self.lib.items[home]["name"] if home else "", "Original": text,
                         "New text": edits.get((fid, i), ""), "Reference": other[i][1] if i in other else ""})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            textsort.write_rows(path, rows, reference)
        except OSError as e:
            raise EditorError(tr("Can't write {file}: {why}").format(file=path.name, why=os_error(e))) from None
        return {"path": str(path), "lines": len(rows)}

    def _text_changes(self, wanted) -> list[dict]:
        """What giving these lines ((language, table, id, game's text, new text)) new text changes: [{language, table,
        id, before, after, lost}]; lines that would stay as they are aren't in it."""
        from . import textsort
        edits = {(t.table, t.id): t.text for t in self.project.texts}
        out = []
        for language, fid, i, game, after in wanted:
            before = edits.get((fid, i), game)
            if after != before:
                out.append({"language": language, "table": str(fid), "id": i, "before": before, "after": after,
                            "lost": textsort.lost(game, after)})
        return out

    def text_import(self, path):
        """Reads a file text_export wrote, changing nothing: {changes, same, unknown, stale}. A row with no New text
        is left out, and text_apply takes the changes. unknown: rows whose language or id the game doesn't have;
        stale: rows whose Original is no longer the game's, since an update."""
        from . import textsort
        self._need_project()
        if not given(path):
            raise EditorError(tr("Choose a file to import"))
        path = Path(path)
        try:
            rows = textsort.read_rows(path)
        except OSError as e:
            raise EditorError(tr("Can't read {file}: {why}").format(file=path.name, why=os_error(e))) from None
        except UnicodeError:
            raise EditorError(tr("{file} isn't saved as UTF-8, so letters outside English may have turned into ?. In "
                                 "Excel, choose Save As and CSV UTF-8 (Comma delimited), then import it again.").format(file=path.name)) from None
        except (ValueError, KeyError, csv.Error):
            raise EditorError(tr("{file} isn't a text export: it needs the columns Language, ID and New text").format(file=path.name)) from None
        known, wanted, unknown, stale, empty = {}, [], 0, 0, 0
        codes = set(self._texts().languages())
        for r in rows:
            new, language = r.get("New text"), str(r.get("Language") or "").strip()
            if not isinstance(new, str) or not new:
                empty += 1
                continue
            if language not in codes:
                unknown += 1
                continue
            if language not in known:
                known[language] = self._text_lines(language)
            lines = known[language]
            try:
                fid, game = lines[int(str(r.get("ID")).strip())]
            except (ValueError, KeyError):
                unknown += 1
                continue
            stale += "Original" in r and r["Original"] != game
            wanted.append((language, fid, int(str(r["ID"]).strip()), game, new))
        changes = self._text_changes(wanted)
        return {"changes": changes, "same": len(wanted) - len(changes), "unknown": unknown, "stale": stale, "empty": empty}

    def text_replace(self, language, find, new, ids=None, case=False, whole=False):
        """What replacing these words in lines of a language would change, in the words only, as text_apply takes it
        (ids: only these; none: all): {changes}. Timing, markup and what the game fills in stay as they are. whole:
        only whole words, not parts of longer ones."""
        from . import textsort
        self._need_project()
        if not isinstance(find, str) or not find or not isinstance(new, str):
            raise EditorError(tr("Type the words to find"))
        lines = self._text_lines(language)
        edits = {(t.table, t.id): t.text for t in self.project.texts}
        chosen = lines if ids is None else {int(i) for i in ids}
        wanted = []
        for i in chosen:
            if i in lines:
                fid, game = lines[i]
                wanted.append((language, fid, i, game, textsort.replaced(edits.get((fid, i), game), find, new, bool(case), bool(whole))))
        return {"changes": self._text_changes(wanted)}

    def text_apply(self, lines):
        """Gives several lines ([{table, id, text}]) new text, as one undo step; back to the game's own text, a line is
        no longer the project's."""
        tx = self._texts()
        try:
            checked = [(int(x["table"]), int(x["id"]), x["text"]) for x in lines]
            was = {(fid, i): tx.table(fid).texts[i] for fid, i, _ in checked}
        except (TypeError, ValueError, OverflowError, KeyError):
            raise EditorError(tr("That line isn't in the game text")) from None
        if not all(isinstance(text, str) for *_, text in checked):
            raise EditorError("A line of text is text")

        def apply(p):
            mine = {(t.table, t.id): t for t in p.texts}
            for fid, i, text in checked:
                e = mine.get((fid, i))
                if text == was[fid, i]:
                    if e:
                        p.texts.remove(e)
                        del mine[fid, i]
                elif e:
                    e.text, e.was = text, was[fid, i]
                else:
                    mine[fid, i] = TextEdit(fid, i, text, was[fid, i])
                    p.texts.append(mine[fid, i])
        return self._edit("text", apply)

    def text_alike(self, id):
        """The subtitles with the same words as this one in US English, this one first: the game has a subtitle per
        script line, and several lines can say the same ("Reloading." is 32). A voice line matched by its words
        alone is one of them (library.py, `subtitle_sure`)."""
        from . import strings
        tx = self._texts()
        subs = {}
        for fid, t in tx.tables("us"):
            if tx.kind(fid) == "subtitles":
                subs.update(t.texts)
        words = lambda t: re.sub(r"[^\w']+", " ", strings.plain(t).lower()).split()
        try:
            id = int(id)
            mine = words(subs[id])
        except (TypeError, ValueError, OverflowError, KeyError):
            raise EditorError(tr("That line isn't a game subtitle")) from None
        return [id, *(i for i, t in subs.items() if i != id and words(t) == mine)]

    def text_voices(self, ids, language):
        """The voice lines that say these subtitles (one, or those with its words), in a text language's voices
        (English where that language has no voices): where each is, to open it in the Library (library.py)."""
        self.require_game()
        try:
            ids = [int(i) for i in ids]
        except (TypeError, ValueError, OverflowError):
            raise EditorError("Subtitle IDs are whole numbers") from None
        return self.lib.subtitle_lines(ids, str(language))

    def text_set(self, table, id, text):
        """Changes one line of the game's text in the open project (undoable). Back to the game's own text, it is
        no longer the project's."""
        if not isinstance(text, str):
            raise EditorError("A line of text is text")
        try:
            table, id = int(table), int(id)
            was = self._texts().table(table).texts[id]
        except (TypeError, ValueError, OverflowError, KeyError):
            raise EditorError(tr("That line isn't in the game text")) from None

        def apply(p):
            mine = next((t for t in p.texts if t.table == table and t.id == id), None)
            if text == was:
                p.texts = [t for t in p.texts if t is not mine]
            elif mine:
                mine.text, mine.was = text, was
            else:
                p.texts.append(TextEdit(table, id, text, was))
        return self._edit("text", apply)

    def text_revert(self, lines):
        """Gives lines ([{table, id}]) back the game's text."""
        try:
            gone = {(int(x["table"]), int(x["id"])) for x in lines}
        except (TypeError, ValueError, KeyError, OverflowError):
            raise EditorError("Those aren't lines of the game text") from None

        def apply(p):
            p.texts = [t for t in p.texts if (t.table, t.id) not in gone]
        return self._edit("text", apply)

    def _export_entry(self, e, whose="game") -> dict:
        """One entry of an export as the window sends it, checked and filled in: the cue's slots as the Library or the
        Audio tab lists them (detail), the name that names its folder and starts its files' names (title), what to
        write and which audio ("mine", the name before "mod", still reads)."""
        if not isinstance(e, dict) or isinstance(e.get("cue"), bool) or not isinstance(e.get("cue"), (str, int)):
            raise EditorError(tr("The export list can't be read. Clear it and add the items again."))
        what, side = e.get("what") or "slots", e.get("whose") or whose
        side = "mod" if side == "mine" else side
        if what not in ("slots", "segments", "cue", "fight") or side not in ("game", "mod", "both"):
            raise EditorError("Unknown export choice")
        if side != "game":
            self._need_project()
        detail = self.cue(e["cue"], mine=side != "game")
        if detail["kind"] in ("sounds", "sound") and what != "slots":
            raise EditorError(tr("A bank's sounds export one by one, because there are no segments to mix"))
        sources = e.get("sources") or ()
        if not isinstance(sources, (list, tuple)):
            raise EditorError("The slots to export are a list of source IDs")
        try:
            fight_ms = max(10_000.0, min(600_000.0, float(e.get("fight_ms") or 180_000)))
        except (TypeError, ValueError):
            raise EditorError("A fight's length is in milliseconds") from None
        # the name the window sends ("AR-23 Liberator", or one typed on the list), else where the cue is
        title = (str(e.get("name") or "").strip()
                 or " - ".join(dict.fromkeys(x for x in [*detail["path"], detail["name"]] if x)))
        return {"cue": str(e["cue"]), "detail": detail, "title": title, "what": what, "whose": side,
                "only": {str(s) for s in sources}, "tails": e.get("tails", True) is not False,
                "loops": loop_count(e.get("loops", 1)), "variants": choices(e.get("variants")),
                "all_variants": bool(e.get("all_variants")), "fight_ms": fight_ms}

    def _export_files(self, e, names, mine, renderer) -> list[tuple[str, tuple]]:
        """The files an entry writes, in order, as (name without extension, what goes in it): ("slot", side, source,
        track number), ("segment", side, segment, variants, track number), ("cue", side, variants) or ("fight", side,
        variants). No audio is read: the names come from the cue and the project alone, so the Export panel can show
        them before anything is written (export_preview). A slot keeps its number in the whole list whichever slots
        are exported, and the Original and the replaced version of one slot or segment sit side by side."""
        from . import render
        what, whose, title = e["what"], e["whose"], e["title"]
        sides = ["game", "mod"] if whose == "both" else [whose]
        tag = {"game": " " + tr("(original)"), "mod": " " + tr("(replaced)")} if whose == "both" \
            else {"game": "", "mod": ""}
        lead = f"{title} - " if names == "full" else ""
        out = []
        if what == "slots":
            slots = list(_slots_of(e["detail"]))
            digits = max(2, len(str(len(slots))))
            for n, (seg, sl) in enumerate(slots, 1):
                sid = int(sl["source"])
                if e["only"] and str(sid) not in e["only"]:
                    continue
                for side in sides:
                    replaced = side == "mod" and sid in mine
                    if not replaced and (sl.get("absent") or sl.get("added")):
                        continue  # nothing in the game files to write: a new take has no Original
                    if side == "mod" and whose == "both" and not replaced:
                        continue  # the same as the Original beside it
                    # a Helldivers 1 group has the name of the item, which starts a full name already
                    said = _slot_name(seg, sl).removeprefix(seg["name"] if lead and e["detail"].get("game") else "")
                    stem = sl.get("file_id", str(sid)) if names == "ids" else f"{lead}{n:0{digits}d} {said.strip()}".strip()
                    out.append((stem + tag[side], ("slot", side, sid, n)))
            return out

        def label(v):
            return "".join(f" ({self._variant_name(g, x)})" for g, x in sorted(v.items()))

        def pick(groups, limit):
            if e["all_variants"]:
                return render.variant_sets(groups, limit)
            return [{g: e["variants"].get(g, vals[0]) for g, vals in groups.items() if vals}]
        if what == "segments":
            named = {s["segment"]: s["name"] for s in e["detail"]["segments_detail"]}
            first = renderer(e["cue"], sides[0])
            for n, (seg_id, seg) in enumerate(first.segments.items(), 1):
                if e["only"] and not e["only"] & {str(sl["source"]) for st in seg["stems"] for sl in st["slots"]}:
                    continue
                if not any(st["clips"] for st in seg["stems"]):
                    continue
                for v in pick(first.switch_groups(seg_id), 64):
                    for side in sides:
                        if side == "mod" and whose == "both" and not _changed(renderer(e["cue"], side), seg_id, seg):
                            continue  # the same as the Original beside it
                        out.append((f"{lead}{n:02d} {named.get(str(seg_id), tr('Segment'))}{label(v)}{tag[side]}",
                                    ("segment", side, seg_id, v, n)))
            return out
        if what == "cue":
            for v in pick(renderer(e["cue"], sides[0]).switch_groups(), 16):
                for side in sides:
                    out.append((f"{title}{label(v)}{tag[side]}", ("cue", side, v)))
            return out
        v = {g: e["variants"].get(g, vals[0]) for g, vals in renderer(e["cue"], sides[0]).switch_groups().items() if vals}
        minutes = round(e["fight_ms"] / 60_000, 1)
        fight = tr("{title} - Fight ({minutes} min)").format(title=title, minutes=f"{minutes:g}")
        return [(f"{fight}{label(v)}{tag[side]}", ("fight", side, v)) for side in sides]

    def _export_renderers(self):
        """A renderer per cue and side for one export or preview (side "mod" renders the mod's version)."""
        made = {}

        def renderer(cue, side):
            if (cue, side) not in made:
                made[(cue, side)] = self._renderer(cue, "mine" if side == "mod" else side)
            return made[(cue, side)]
        return renderer

    def export_preview(self, entries, fmt="wav", names="full", apart=True, limit=8):
        """What export_list would write, without writing anything: {folders: [{name, files (the first `limit`, with
        their extension), total, error}], total}. The Export panel shows it while the choices change; an entry that
        can't be exported says why in its folder."""
        from . import render
        self.require_game()
        if not isinstance(entries, list):
            raise EditorError(tr("The export list can't be read. Clear it and add the items again."))
        ext = "wem" if fmt == "wem" else render.FORMATS.get(fmt, ("wav",))[0]
        names = names if names in ("full", "short", "ids") else "full"
        renderer, folders = self._export_renderers(), []
        mine = None
        for raw in entries:
            try:
                e = self._export_entry(raw)
                if mine is None and e["whose"] != "game":
                    mine = self._mine()
                files = self._export_files(e, names, mine or {}, renderer)
            except EditorError as err:
                name = raw.get("name") if isinstance(raw, dict) else ""
                folders.append({"name": _filename(str(name or tr("Export"))), "files": [], "total": 0,
                                "error": str(err)})
                continue
            folders.append({"name": _filename(e["title"]), "files": [f"{_filename(s)}.{ext}" for s, _ in files[:limit]],
                            "total": len(files)})
        return {"folders": folders, "total": sum(f["total"] for f in folders)}

    def export_list(self, entries, folder, whose="game", fmt="wav", apart=True, names="full"):
        """Exports entries (the export list, or the open item from the Export panel) as one background job. Each entry
        is a cue (a bank's sounds, a piece of music), optionally only some of its slots ("sources"), a "name" (its
        folder's, and the start of its files' names), what to write ("what": slots, segments, cue or fight; slots when
        not given) and which audio ("whose": game, mod or both; `whose` when not given), with a segment's lead-in and
        ring-out ("tails"), how many times a whole piece plays the part that repeats ("loops"), its variants, and a
        fight's length ("fight_ms"). apart: a folder for each entry, named after it, else all in folder. names: "full"
        (the entry's name, a number, the sound or segment), "short" (without the entry's name) or "ids" (a slot by its
        source ID). fmt "wem" writes the game's own files of the Original, slot by slot. "mod" writes new audio where
        a slot has some and the Original elsewhere, each at the Make-Up Gain the mod gives it."""
        from . import render
        self.require_game()
        if fmt not in (*render.FORMATS, "wem") or fmt == "preview":
            raise EditorError(f"Unknown format {fmt}")
        if names not in ("full", "short", "ids"):
            raise EditorError("File names are full, short or source IDs")
        if not isinstance(entries, list) or not entries:
            raise EditorError(tr("The export list is empty"))
        checked = [self._export_entry(e, whose) for e in entries]
        if fmt == "wem" and any(e["what"] != "slots" or e["whose"] != "game" for e in checked):
            raise EditorError(tr("WEM files are the Original, slot by slot. Choose another format for the rest."))
        if fmt == "wem" and any(e["detail"].get("game") == "hd1" for e in checked):
            raise EditorError(tr("Helldivers 1 has no WEM files. Choose another format for it."))
        folder = out_folder(folder)
        ext = "wem" if fmt == "wem" else render.FORMATS[fmt][0]
        modded = any(e["whose"] != "game" for e in checked)
        p = self.project if modded else None
        originals = {self._target(t): db for t, db in p.gains.items()} if p else {}

        def run(job):
            mine = self._mine() if modded else {}
            renderer = self._export_renderers()
            job.step(tr("Getting ready"))
            plan = [(e, folder / _filename(e["title"]) if apart else folder, self._export_files(e, names, mine, renderer))
                    for e in checked]
            if not any(files for *_, files in plan):
                raise EditorError(tr("There was nothing to export"))  # the job's notice reads "Export failed: …"
            # the slots the game files have no audio for: why fewer files came out than the list counts
            absent = sum(bool(sl.get("absent")) for e in checked if e["what"] == "slots" and e["whose"] != "mod"
                         for _, sl in _slots_of(e["detail"]) if not e["only"] or str(sl["source"]) in e["only"])
            job.total = 100 * sum(len(files) for *_, files in plan)
            used, written = set(), []

            def unique(where, stem):
                stem = base = _filename(stem)
                k = 2
                while str(where / stem).lower() in used:  # the same slot listed twice into one folder
                    stem, k = f"{base} {k}", k + 1
                used.add(str(where / stem).lower())
                return where / f"{stem}.{ext}"
            for e, where, files in plan:
                where.mkdir(parents=True, exist_ok=True)
                album = f"Helldivers {1 if e['detail'].get('game') == 'hd1' else 2} - {e['title']}"
                seg_names = {s["segment"]: s["name"] for s in e["detail"]["segments_detail"]}
                for stem, how in files:
                    job.check()
                    path, base = unique(where, stem), 100 * len(written)
                    kind, side = how[0], how[1]
                    job.step(path.stem, base)
                    if kind == "slot":
                        sid, n = how[2], how[3]
                        if fmt == "wem":
                            path.write_bytes(self.ix.wem(sid))
                        else:
                            m = mine.get(sid) if side == "mod" else None
                            gain = m.gain_db if m else originals.get(sid, 0.0) if side == "mod" else 0.0
                            render.transcode(m.path if m else self.vanilla_wav(sid), path, fmt,
                                             {"title": path.stem, "album": album, "track": n}, gain_db=gain)
                        job.say(path.name)
                    else:
                        r = renderer(e["cue"], side)
                        if kind == "segment":
                            seg_id, v, n = how[2], how[3], how[4]
                            plan_ = r.plan(seg_id, v)
                            audio = r.segment(seg_id, v, plan=plan_)
                            if not e["tails"]:
                                audio = audio[render.frames(plan_.entry_ms):render.frames(plan_.exit_ms)]
                            change = render.write(path, audio, fmt, {"title": path.stem, "album": album, "track": n})
                        else:
                            v, fight = how[2], kind == "fight"
                            order = self._fight(r, "mine" if side == "mod" else side, {"ms": e["fight_ms"]})[0] if fight else None
                            loops = 1 if fight else e["loops"]
                            layout = r.layout(v, loops, order)

                            def on_segment(i, count, seg_plan, base=base):
                                job.step(tr("{segment}, {n} of {total}").format(
                                    segment=seg_names.get(str(seg_plan.segment), tr("segment")), n=i + 1, total=count),
                                    base + int(90 * i / max(1, count)))
                            pieces = _then(r.stream(v, loops, layout, on_segment),
                                           lambda base=base, name=path.name: job.step(
                                               tr("Writing {file}").format(file=name), base + 90))
                            change = render.write(path, pieces, fmt, {"title": path.stem, "album": album})
                        job.say(tr("{file} (turned down {db} dB to avoid clipping)").format(file=path.name,
                                                                                           db=f"{-change:.1f}")
                                if change else path.name)
                    written.append(str(path))
            job.done, job.doing = job.total, ""
            return {"files": len(written), "folder": str(folder), "first": written[0], "absent": absent}

        def guarded(job):
            try:
                return run(job)
            except (render.RenderError, subprocess.CalledProcessError) as e:
                raise EditorError(str(e)) from None
        return self._start("export", guarded, checked[0]["title"] if len(checked) == 1 else tr("the export list"))


def _slots_of(detail):
    """(segment, slot) for every slot of a cue the game plays, each source once, in list order: what exports as
    "each slot"."""
    seen = set()
    for seg in detail["segments_detail"]:
        for st in seg["stems"]:
            for sl in st["slots"]:
                if sl["unused"] or sl["source"] in seen:
                    continue
                seen.add(sl["source"])
                yield seg, sl


def _unconvertible(paths) -> str | None:
    """What stops these files from encoding where ffmpeg isn't there (Audiodiver Utils): any but a .wem and a 16-bit
    WAV at 48 kHz, mono or stereo, needs converting. None when ffmpeg is there or no file needs it."""
    if wem.has_ffmpeg():
        return None
    names = [Path(p).name for p in dict.fromkeys(paths) if wem.needs_ffmpeg(p)]
    if not names:
        return None
    return ntr("{files} needs converting, which Audiodiver Utils can't do. Give a 16-bit WAV at 48 kHz or a .wem, or "
               "use the full Audiodiver.",
               "{files} need converting, which Audiodiver Utils can't do. Give 16-bit WAVs at 48 kHz or .wem files, "
               "or use the full Audiodiver.", len(names)).format(files=", ".join(names))


def _slot_name(seg, sl) -> str:
    """A slot as an exported file names it: its segment or group, the take (told apart by its label: "Take 3", or
    what a voice line says) and its variant."""
    var = f" ({sl['variant'].split(': ', 1)[-1]})" if sl["variant"] else ""
    take = sl["label"] if seg.get("group") and sl["label"] not in seg["name"] else ""
    return f"{seg['name']}{' ' + take if take else ''}{var}"


def _changed(r, seg_id, seg) -> bool:
    """Whether the mod plays a segment otherwise than the game (render.SegmentPlan.changed), from the renderer's
    settings alone, without reading any audio: new audio or a gain on a slot, a level on a track, moved cue points."""
    return bool(r.overrides.get(seg_id)) or any(sl["source"] in r.mine or r.originals.get(sl["source"])
                                                for st in seg["stems"] for sl in st["slots"]) \
        or any(r.levels.get(st["track"]) for st in seg["stems"])


def _then(pieces, after):
    """pieces, then a call once they are used up (a progress step between rendering and encoding)."""
    yield from pieces
    after()


def _game_updated(p: Project, game, last) -> bool:
    """Whether the game updated since the project's last build (last: _last_build's): the build was made on an
    older game version, or, for a build from before projects noted that, its ZIP is older than Steam's last update
    of the game. Its banks' copies of what many banks share are then stale and can mute the game's sounds."""
    if not last:
        return False
    if p.built_for:
        if p.built_for.isdigit() and game.version.isdigit():
            return int(p.built_for) < int(game.version)  # a computer with an older game says nothing
        return p.built_for != game.version
    return "updated" in game.steam and last["modified"] < game.steam["updated"]


def build_inputs(p: Project) -> str:
    """A fingerprint of what a build of the project is made from: its file but for its notes and its build records,
    and the size and time of each file it uses, so audio changed in another program counts too."""
    import hashlib
    import json
    d = p.to_json()
    for k in ("version", "built_for", "built_from", "build_folder", "notes", "tabs"):
        d.pop(k, None)
    files = {f for r in p.replacements for f in p.files_of(r) if f} | {p.icon.get("image") or ""}
    stats = {}
    for rel in sorted(f for f in files if isinstance(f, str) and f):
        try:
            st = p.file(rel).stat()
            stats[rel] = [st.st_size, st.st_mtime_ns]
        except OSError:
            stats[rel] = None
    return hashlib.sha1(json.dumps([d, stats], sort_keys=True).encode()).hexdigest()[:16]


def _rebuild(p: Project, game_updated: bool, last) -> str | None:
    """Why the mod in the build folder isn't the project as it is now: "new" (no build yet), "game" (the game updated
    since), "changed" (the project did), or None. A build from before projects noted what it was made from says
    nothing until the next one."""
    if not Session._has_work(p):
        return None  # nothing to build
    if not last:
        return "new"
    if game_updated:
        return "game"
    if p.built_from and p.built_from != build_inputs(p):
        return "changed"
    return None


def _last_build(folder: Path, slug: str):
    """The newest build of a mod in its build folder (other mods may build into the same folder): its ZIP,
    <slug>-<version>.zip, or, for a build without one, its folder of patch files, <slug>-<version>. {zip (the ZIP or
    that folder), mb, modified}, or None. A folder beside a ZIP of its name is that ZIP's build."""
    try:
        made = [(f.stat(), f) for f in folder.glob(f"{slug}-*")
                if (f.suffix == ".zip" and f.is_file() or f.suffix == "" and f.is_dir()) and f.stem[len(slug) + 1:].isdigit()
                and not (f.is_dir() and f.with_suffix(".zip").is_file())]
    except OSError:
        return None
    if not made:
        return None
    st, f = max(made, key=lambda z: z[0].st_mtime)
    return {"zip": str(f), "mb": round(_size(f) / 1e6, 1), "modified": st.st_mtime}


def _size(path: Path) -> int:
    """A file's size, or the size of the files in a folder."""
    try:
        return path.stat().st_size if path.is_file() else sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    except OSError:
        return 0


def _digest(patch: Path) -> str:
    """A short fingerprint of a patch file and its .stream: what tells two mods' patches of one archive apart."""
    import hashlib
    h = hashlib.sha1()
    for f in (patch, patch.with_name(patch.name + ".stream")):
        try:
            with open(f, "rb") as r:
                while chunk := r.read(1 << 20):
                    h.update(chunk)
        except OSError:
            pass  # no .stream: the patch alone
    return h.hexdigest()[:8]


def projects_info(paths):
    """What the Home tab lists for each recent project: whether the file is still there, the mod's name, the game it
    makes a mod for ("hd1" or "hd2", so Home offers only the selected game's) and when it was last saved."""
    import json
    from .project import FORMATS, GAMES
    out = []
    for path in paths if isinstance(paths, list) else []:
        f = Path(str(path))
        info = {"path": str(path), "exists": False, "readable": False, "name": f.stem, "game": "hd2", "modified": None}
        try:
            info["modified"] = f.stat().st_mtime
            info["exists"] = f.is_file()
            d = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("audiodiver") in FORMATS and not isinstance(d.get("audiodiver"), bool):
                info["name"] = str(d.get("name") or f.stem)
                info["game"] = d.get("game") if d.get("game") in GAMES else "hd2"
                info["readable"] = True
        except (OSError, ValueError, AttributeError):
            pass  # moved, deleted or not a project: the list says which
        out.append(info)
    return out


def project_icon(path) -> bytes:
    """The icon of a project that isn't open (Home's recent project), as the build packages it (PNG bytes). Only an
    Audiodiver project file is read."""
    from .build import BuildError, icon_bytes
    f = Path(str(path))
    if f.suffix.lower() != ".audi" or not f.is_absolute() or not f.is_file():
        raise EditorError(tr("{file} isn't a project").format(file=f.name))
    try:
        return icon_bytes(Project.load(f))
    except (OSError, ValueError, BuildError) as e:  # ValueError: not a project, or a newer one
        raise EditorError(f"{f.name}: {os_error(e) if isinstance(e, OSError) else e}") from None


# the media types of the images a mod's manifest can name as the icon (repatch.IMAGE_TYPES)
IMAGE_MEDIA = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
               ".bmp": "image/bmp", ".gif": "image/gif"}


def mod_icon(path) -> tuple[bytes, str]:
    """The image a mod's manifest names as the mod's icon (Import Mod shows it), as it is, and its media type. Only
    a mod (a ZIP, a folder or a patch file) is read, and of it only the image the manifest names among the mod's
    own files."""
    from .repatch import RepatchError, scan
    f = Path(str(path))
    if not f.is_absolute() or not f.exists():
        raise EditorError(tr("{path} wasn't found").format(path=f))
    try:
        found = scan(f)
        data = found.read(found.icon) if found.icon else None
    except RepatchError as e:
        raise EditorError(str(e)) from None
    except OSError as e:
        raise EditorError(tr("Can't read {file}: {why}").format(file=f.name, why=os_error(e))) from None
    if not data:
        raise EditorError(tr("{file} has no icon").format(file=f.name))
    return data, IMAGE_MEDIA.get(PurePosixPath(found.icon).suffix.lower(), "application/octet-stream")


# What Audiodiver keeps on disk to save time, by what it costs to lose: previews are made again as you listen,
# encoded audio at the next build, the mods Combine read when they are read again. The game index and the logs are
# not offered for clearing.
CACHE_KINDS = {"previews": ("preview", "render", "peaks"), "encoded": ("wem", "akd"), "combine": ("combine",)}


def cache_info():
    """{folder, previews, encoded, combine}: where the cache is and how many bytes each clearable part takes."""
    def size(name):
        total = 0
        for f in (CACHE_DIR / name).rglob("*"):
            try:
                total += f.stat().st_size if f.is_file() else 0
            except OSError:
                pass  # gone meanwhile
        return total
    return {"folder": str(CACHE_DIR), **{kind: sum(size(n) for n in names) for kind, names in CACHE_KINDS.items()}}


def cache_clear(kind):
    """Deletes one part of the cache. Files in use (a preview that is playing, a render being written) are skipped:
    Windows won't delete an open file, and they are not worth failing over."""
    if kind not in CACHE_KINDS:
        raise EditorError(f"Unknown cache {kind}")
    for name in CACHE_KINDS[kind]:
        for f in (CACHE_DIR / name).rglob("*"):
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass
    return cache_info()


def _filename(stem: str) -> str:
    """stem made safe as a Windows file name."""
    for ch in '<>:"/\\|?*':
        stem = stem.replace(ch, " ")
    return " ".join(stem.split()).rstrip(". ")[:180]


def reveal(path):
    """Opens Explorer at path (used when the UI runs in a plain browser)."""
    from .host import open_folder
    open_folder(Path(path))
