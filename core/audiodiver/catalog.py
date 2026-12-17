"""Names the cue map for people: the All cues tree (Ship ▸ First load, Combat ▸ Terminids…), cue and slot names, notes
and locks. Sources of names, in order: the curated catalog (data/catalog.json), the Music view's names
(musiclist.py: "Terminid exploring · Idle", "Terminids: Battle → Exploring"), the community spreadsheet's labels
(data/labels.json), cracked Wwise names (data/names.json), then the raw ids. Single clips can also have notes
(data/notes.json): a label where the spreadsheet has none, what the clip is, and warnings found in game. The
Helldivers' exertions have theirs in data/exertions.json (tools/import_exertions.py), in the same shape.

The data stays in English here, as searches and comparisons go by it; what goes out is in the language in use
(i18n.dtr): names after title case, labels part by part (" · "), notes and tags as they are written.
"""
import collections
import json
import re
from functools import cached_property
from importlib import resources

from .cuemap import CueMap, slots
from .game import stream_id
from .i18n import N_, dtr, tr
from .titles import named, shown, title

# the All cues tree's top groups, in order. The tree's paths are worked out in English: data/catalog.json names the
# same groups, and its paths and these must be one tree. They are translated as they go out (_path)
GROUP_ORDER = ["Ship", "Hellpod", "Mission", "Combat", "Post-Mission", "Menu", "Stingers", "Other", "Unused",
               "Transitions"]
# the groups the code names (the others come from data/catalog.json)
PATH_WORDS = {"Transitions": N_("Transitions"), "Stingers": N_("Stingers"), "Unused": N_("Unused"),
              "Old Tutorial": N_("Old Tutorial"), "Combat": N_("Combat"), "Event Layers": N_("Event Layers"),
              "Other": N_("Other"), "Event-Driven": N_("Event-Driven")}
QUIET_GROUPS = {"MUSIC", "music_credits_switch", "music_extraction", "music_objective_stingers", "534536019"}
LOCK_WORDS = re.compile(r"do(?:n'?t| not) touch", re.I)


def _data(name):
    return json.loads(resources.files("audiodiver").joinpath("data", name).read_text(encoding="utf-8"))


def label_shown(label: str) -> str:
    """A label from the data files (a slot's, a clip's) in the language in use, part by part: "Drowning · Voice 1"
    is "Drowning" and "Voice 1" in the data catalog."""
    return " · ".join(dtr(part) for part in label.split(" · ")) if label else label


def _clips(groups) -> dict[str, dict]:
    """data/notes.json by clip: {id: {"label", "notes": [{"text", "tag"?, "warn"?}], "min_ms"}}."""
    out = {}
    for g in groups:
        note = {"text": g["note"], **{k: g[k] for k in ("tag", "warn") if k in g}} if "note" in g else None
        for i in g["ids"]:
            c = out.setdefault(i, {})
            if "label" in g:
                c.setdefault("label", g["label"])
            if note:
                c.setdefault("notes", []).append(note)
            if "min_ms" in g:
                c["min_ms"] = g["min_ms"]
    return out


class Catalog:
    def __init__(self, cuemap: CueMap):
        self.cm = cuemap
        cat = _data("catalog.json")
        self.names = {int(k): v for k, v in _data("names.json").items()}
        # a guess marked "(?)" in the workbooks is shown as a plain name (the app states what it knows; app/README.md)
        self.labels = {k: [re.sub(r"\s*\(\?\)", "", x).strip() for x in v] for k, v in _data("labels.json").items()}
        self.clips = _clips(_data("notes.json")["groups"] + _data("exertions.json")["groups"])
        self.curated = {int(k): v for k, v in cat["cues"].items()}
        self.factions, self.faction_group = cat["factions"], int(cat["faction_group"])
        self.events, self.values, self.groups = cat["events"], cat["values"], cat.get("groups", {})

    def name(self, i) -> str:
        return i if isinstance(i, str) else self.names.get(i, str(i))

    def slot_labels(self, sid: int) -> list[str]:
        return self.labels.get(str(sid), []) + self.labels.get(str(stream_id(sid)), [])

    def clip(self, sid: int) -> dict:
        """The notes on one clip (data/notes.json): its "label", "notes" and "min_ms", where it has them, in English."""
        return self.clips.get(str(sid)) or self.clips.get(str(stream_id(sid))) or {}

    def clip_label(self, sid: int) -> str:
        """The label the notes give a clip, in the language in use ("" without one)."""
        return label_shown(self.clip(sid).get("label", ""))

    def clip_notes(self, sid: int) -> dict:
        """What a slot carries of its clip's notes besides the label, in the language in use."""
        c = self.clip(sid)
        out = {k: c[k] for k in ("notes", "min_ms") if k in c}
        if "notes" in out:
            out["notes"] = [{**n, "text": dtr(n["text"]), **({"tag": dtr(n["tag"])} if "tag" in n else {})}
                            for n in out["notes"]]
        return out

    def cue_labels(self, cue) -> list[str]:
        out = list(self.labels.get(str(cue["id"]), []))
        for sid in slots(cue):
            out += [l for l in self.slot_labels(sid) if l not in out]
        return out

    # --- naming
    def _label_name(self, cue) -> str | None:
        bases = collections.Counter()
        for l in self.cue_labels(cue):
            if not LOCK_WORDS.search(l):
                bases[re.sub(r"\s*(?:#\s*\d+|Cue \d+|\(\?\))\s*$", "", l).strip()] += 1
        return bases.most_common(1)[0][0] if bases else None

    @cached_property
    def music(self):
        """The Music view (musiclist.MusicList), built on this catalog's names and labels."""
        from .musiclist import MusicList
        return MusicList(self)

    def _detail(self, cue) -> str:
        """The conditions that tell this cue apart, e.g. 'forest / grassland · arrival'. The values data/catalog.json
        names are in the language in use; the game's own state names are as the game writes them."""
        groups = collections.defaultdict(list)
        for ctx in cue["contexts"]:
            for g, v in ctx:
                g = self.name(g)
                if g in QUIET_GROUPS or g in ("event", "bridge", "stinger") or g == self.name(self.faction_group):
                    continue
                v = self.name(v)
                v = dtr(self.values[v]) if v in self.values else v.removeprefix("music_").replace("_", " ")
                if v not in groups[g]:
                    groups[g].append(v)
        parts = []
        for g, vs in sorted(groups.items(), key=lambda kv: (kv[0].isdigit(), kv[0])):
            names = [v for v in vs if not v.isdigit()]
            if names and len(vs) <= 4:
                parts.append(" / ".join(sorted(names)))
        return " · ".join(parts[:3])

    def _path(self, cue, cur) -> tuple[list[str], list[str]]:
        """Where a cue is in the All cues tree: (the path in English, which orders the tree; the path as it goes
        out, in the language in use)."""
        conds = [(self.name(g), self.name(v)) for ctx in cue["contexts"] for g, v in ctx]
        faction = next((self.factions.get(v, v) for g, v in conds if g == self.name(self.faction_group)), None)
        event = next((v for g, v in conds if g == "event"), None)
        if "path" in cur:
            return [title(x) for x in cur["path"]], [named(x) for x in cur["path"]]
        if cue["kind"] == "bridge":
            path = ["Transitions"]
        elif cue["kind"] == "stinger":
            path = ["Stingers"]
        elif ("MUSIC", "music_tutorial_old") in conds:
            path = ["Unused", "Old Tutorial"]
        elif faction:
            path = ["Combat", faction]
        elif event in self.events:
            path = ["Combat", self.events[event], "Event Layers"]
        elif event:
            path = ["Other", "Event-Driven"]
        else:
            path = ["Other"]
        return [title(x) for x in path], [tr(PATH_WORDS[x]) if x in PATH_WORDS else named(x) for x in path]

    def describe(self, cue) -> dict:
        cur = self.curated.get(cue["id"], {})
        labels = self.cue_labels(cue)
        locked = any(LOCK_WORDS.search(l) for l in labels)
        notes = dtr(cur.get("notes", ""))
        name = named(cur["name"]) if cur.get("name") else self.music.label(cue["id"])
        if not name and slots(cue) and not self.music.targets(cue):
            name = tr("Filler (Do Not Touch)")  # nothing a replacement may change
        other = self._label_name(cue)  # the name labels.json gives it
        if other and not cur and name and not locked:
            notes = (notes + " " if notes else "") + tr("Also called '{name}'.").format(name=dtr(other))
        if locked:
            notes = (notes + " " if notes else "") + tr("Do not touch. Replacing it makes the music stutter.")
        return {"path": self._path(cue, cur)[1],
                "name": shown(name or (named(other) if other else "") or self._numbered_name(cue)),
                "detail": self._detail(cue), "notes": notes, "locked": locked, "curated": bool(cur),
                "slot_pattern": cur.get("slot"), "slot_first": cur.get("slot_first")}

    @staticmethod
    def _numbered_name(cue) -> str:
        """The name of a cue nothing else names: its kind and its id."""
        kind, cid = cue["kind"], cue["id"]
        if kind == "playlist":
            return tr("Playlist {id}").format(id=cid)
        if kind == "segment":
            return tr("Segment {id}").format(id=cid)
        if kind == "bridge":
            return tr("Bridge {id}").format(id=cid)
        if kind == "stinger":
            return tr("Stinger {id}").format(id=cid)
        return f"{kind.title()} {cid}"

    def variant(self, group: int, value: int) -> str:
        """'biome: forest' for the switch value a slot plays on ('' if it always plays). What data/catalog.json names
        is in the language in use; a value the game names is as the game writes it."""
        if not value:
            return ""
        v = self.name(value)
        v = dtr(self.values[v]) if v in self.values else v
        g = self.groups.get(self.name(group))
        if v.isdigit():  # unnamed in the game data; a short tail of its id keeps two of them apart
            v = tr("variant {id}").format(id=v[-4:])
        return tr("{group}: {value}").format(group=dtr(g), value=v) if g else v

    # --- views for the editor
    @cached_property
    def entries(self) -> list[dict]:
        out, en_path = [], {}  # en_path: an entry's path in English, which orders the tree
        for cue in self.cm.cues.values():
            sl = slots(cue)
            if not sl:  # silent segments: nothing to replace
                continue
            d = self.describe(cue)
            en_path[str(cue["id"])] = self._path(cue, self.curated.get(cue["id"], {}))[0]
            out.append({"id": str(cue["id"]), "kind": cue["kind"], **d,
                        "segments": len(cue["segments"]), "slots": [str(s) for s in sl],
                        "duration_ms": sum(s["duration_ms"] for s in cue["segments"]),
                        "archives": len(cue["archives"]), "contexts": len(cue["contexts"])})
        names = collections.Counter((tuple(e["path"]), e["name"]) for e in out)
        for e in out:  # same name in the same group: tell them apart by condition, else by number
            if names[(tuple(e["path"]), e["name"])] > 1 and e["detail"]:
                e["name"] += f" · {e['detail']}"
        names = collections.Counter((tuple(e["path"]), e["name"]) for e in out)
        seen = collections.Counter()
        for e in sorted(out, key=lambda e: int(e["id"])):
            key = (tuple(e["path"]), e["name"])
            if names[key] > 1:
                seen[key] += 1
                e["name"] += f" #{seen[key]}"
        for e in out:
            e["name"] = shown(e["name"])  # the conditions added above are part of the name now
        rank = lambda e: (GROUP_ORDER.index(en_path[e["id"]][0]) if en_path[e["id"]][0] in GROUP_ORDER else 99,
                          en_path[e["id"]], not e["curated"], e["name"].lower())
        return sorted(out, key=rank)

    def _layered(self, s: dict, stems: list, heard: set) -> list:
        """A segment whose tracks each switch between two sources of one layer (low and high in the Extraction
        music), laid out by layer: each slot named for its layer ("Percussion" and "Melody" where the clip names
        say which, else "Layer 1", "Layer 2") with its number in "layer", a layer's slots together, low before high.
        The clip names alone were mixed up: some called the high audio calm, some named two layers alike."""
        up = {sid: sid for sid in heard}

        def root(x):
            while up[x] != x:
                up[x] = up[up[x]]
                x = up[x]
            return x
        for st in s["stems"]:  # a track's sources are one layer
            ids = [sl["source"] for sl in st["slots"] if sl["source"] in heard]
            for a in ids[1:]:
                up[root(a)] = root(ids[0])
        order = list(dict.fromkeys(root(sl["source"]) for st in s["stems"] for sl in st["slots"] if sl["source"] in heard))
        labels = {int(sl["source"]): sl["label"] for st in stems for sl in st["slots"]}
        perc = re.compile(r"(?<![!\w])Perc", re.I)
        plain = re.compile(r"!\s*Perc|\b(Calm|Intense) Cue", re.I)
        kinds = []
        for r in order:
            words = [labels.get(sid, "") for sid in heard if root(sid) == r]
            kinds.append("perc" if any(perc.search(w) for w in words) and not any(plain.search(w) for w in words)
                         else "plain" if any(plain.search(w) for w in words) and not any(perc.search(w) for w in words) else "")
        if len(order) == 2 and kinds.count("") == 1 and set(kinds) - {""} in ({"perc"}, {"plain"}):  # one known: the other is the other
            kinds = [k or ("plain" if "perc" in kinds else "perc") for k in kinds]
        named = len(set(kinds)) == len(kinds) and "" not in kinds
        if named:  # Percussion first, in every segment alike
            order = [r for _, r in sorted(zip(kinds, order), key=lambda x: x[0] != "perc")]
            kinds = sorted(kinds, key=lambda k: k != "perc")
        name = {r: (tr("Percussion") if k == "perc" else tr("Melody")) if named else tr("Layer {n}").format(n=i + 1)
                for i, (r, k) in enumerate(zip(order, kinds))}
        for st in stems:
            for sl in st["slots"]:
                r = root(int(sl["source"]))
                sl["label"], sl["layer"] = name[r], order.index(r)
        # low before high (the tracks list their switch values in no one order), by the game's name of the value
        level = {sl["source"]: str(self.name(sl["variant"])).lower() for st in s["stems"] for sl in st["slots"] if not sl["unused"]}
        rank = lambda st: {"low": 0, "calm": 0, "medium": 1, "high": 2, "intense": 2}.get(level.get(int(st["slots"][0]["source"]), ""), 1)
        return sorted(stems, key=lambda st: (st["slots"][0]["layer"], rank(st)))

    @cached_property
    def _levels(self) -> list[str]:
        return list(_data("music.json")["intensity"])  # the intensities in the order the Music view lists them

    def _by_layer(self, s: dict, stems: list, curated: list | None = None) -> list:
        """The layers of a segment whose tracks don't mirror each other (that is `_layered`). The tracks of a segment
        play together, so each is a layer, except the tracks of one switch: they take turns, so they are one layer.
        Each slot of a segment of several layers gets its layer's number in "layer", so Slice a song fills the layer
        it cuts into, in every state, and mutes the others (editor.fill_sources). Named:
        - by data/catalog.json, where the cue has "layers" ([{"name", "slots": [source ids]}], in order): each slot
          for its layer, the layers in that order in every segment, the slots no layer lists after them. The bridge
          music's clip labels named one white noise "Ship Ambience" and the other "white noise #2".
        - else, where the clip labels can't tell the layers apart (each layer of the exploring music is labeled
          "Terminid Combat Music"): "Layer 1", "Layer 2", the plain tracks first, a switch's tracks in the order of the
          intensities. A label the notes give the clip (data/notes.json) says which piece it is, so it stays, with the
          layer after it ("Stealth · Layer 1"); the spreadsheet's labels name the whole cue.
        - else as the labels are, in the game's order.
        A single layer gets no number: its rows, told apart by the condition tags, take turns."""
        group = {str(st["track"]): st["switch_group"] for st in s["stems"] if st["switch_group"]}
        key = lambda st: ("switch", group[st["track"]]) if st["track"] in group else ("track", st["track"])
        keys = sorted(dict.fromkeys(key(st) for st in stems), key=lambda k: k[0] == "switch")  # else in the game's order
        if len(keys) > 1:
            for st in stems:
                for sl in st["slots"]:
                    sl["layer"] = keys.index(key(st))
        if curated:
            at = {str(sid): i for i, layer in enumerate(curated) for sid in layer["slots"]}
            for st in stems:
                for sl in st["slots"]:
                    if sl["source"] in at:
                        sl["label"] = named(curated[at[sl["source"]]]["name"])
            return sorted(stems, key=lambda st: min((at.get(sl["source"], len(curated)) for sl in st["slots"]),
                                                     default=len(curated)))
        names = [sl["label"] for st in stems for sl in st["slots"] if sl["label"]]
        if len(keys) < 2 or len(names) == len(set(names)):
            return stems
        values = {str(st["track"]): [str(self.name(sl["variant"])) for sl in st["slots"] if sl["variant"]] for st in s["stems"]}
        level = lambda st: min((self._levels.index(v) for v in values.get(st["track"], []) if v in self._levels),
                               default=len(self._levels))
        for st in stems:
            for sl in st["slots"]:
                layer = tr("Layer {n}").format(n=keys.index(key(st)) + 1)
                noted = sl["label"] and not any(not LOCK_WORDS.search(l) for l in self.slot_labels(int(sl["source"])))
                sl["label"] = f"{sl['label']} · {layer}" if noted else layer
        return sorted(stems, key=lambda st: (keys.index(key(st)), level(st)))

    def cue(self, cue_id: int) -> dict:
        """A cue with its segments, stems and slots, named. KeyError for an id that is no cue, and for a cue with
        nothing to replace in it (silent segments), which `entries` leaves out."""
        cue = self.cm.cues[cue_id]
        d = next((e for e in self.entries if e["id"] == str(cue_id)), None)
        if d is None:
            raise KeyError(cue_id)
        pattern = d["slot_pattern"]
        cur = self.curated.get(cue_id, {})
        segments = []
        for n, s in enumerate(cue["segments"]):
            stems = []
            # a source each track lists but places on its timeline in one track only (the Extraction music: each
            # track holds a layer's low and high audio and plays one): shown once, where it plays
            heard = {sl["source"] for st in s["stems"] for sl in st["slots"] if not sl["unused"]}
            mirrored = any(sl["unused"] and sl["source"] in heard for st in s["stems"] for sl in st["slots"])
            for k, st in enumerate(s["stems"]):
                out_slots = []
                for sl in st["slots"]:
                    sid = sl["source"]
                    if mirrored and sl["unused"] and sid in heard:
                        continue
                    labels = self.slot_labels(sid)
                    out_slots.append({
                        "source": str(sid), "duration_ms": sl["duration_ms"], "unused": sl["unused"],
                        "variant": self.variant(st["switch_group"], sl["variant"]),
                        "label": label_shown(next((l for l in labels if not LOCK_WORDS.search(l)), "")) or
                                 self.clip_label(sid),
                        "locked": any(LOCK_WORDS.search(l) for l in labels),
                        "also_in": [str(c) for c in self.cm.by_source[sid] if c != cue_id],
                        **self.clip_notes(sid),
                    })
                if out_slots:
                    stems.append({"track": str(st["track"]), "type": st["type"],
                                  "switch_group": self.name(st["switch_group"]) if st["switch_group"] else "",
                                  "slots": out_slots})
            if mirrored:
                stems = self._layered(s, stems, heard)
            elif len(stems) > 1 or cur.get("layers"):
                stems = self._by_layer(s, stems, cur.get("layers"))
            numbered = False  # a name made up here, "Segment 3": the Library puts the cue's name before it
            if n < len(cur.get("segments", [])):
                name = named(cur["segments"][n])
            elif n == 0 and d["slot_first"]:
                name = named(d["slot_first"])
            elif pattern:  # "Loadout #{n0}": translated as a whole, numbers filled in after
                try:
                    name = named(pattern).format(n=n + 1, n0=n)
                except (KeyError, IndexError, ValueError):  # a translation that lost a field
                    name = title(pattern).format(n=n + 1, n0=n)
            else:
                name, numbered = tr("Segment {n}").format(n=n + 1), True
            segments.append({"segment": str(s["segment"]), "name": name, "depth": s["depth"], "loop": s["loop"],
                             "duration_ms": s["duration_ms"], "entry_ms": s["entry_ms"], "exit_ms": s["exit_ms"],
                             "stems": stems, **({"numbered": True} if numbered else {})})
        contexts = [" & ".join(f"{self.name(g)}={self.values.get(self.name(v), self.name(v))}" for g, v in ctx)
                    for ctx in cue["contexts"][:12]]
        return {**d, "archive_names": cue["archives"], "segments_detail": segments, "context_list": contexts,
                "labels": [l if LOCK_WORDS.search(l) else label_shown(l) for l in self.cue_labels(cue)[:20]]}
