// The Index as the app looks things up in it, what a project covers of an item or a part, and the transitions and
// stingers that would still play the original next to new music.
import { plural, t } from "@lingui/core/macro";
import { andList, type Assignment, type Category, type Index, type MusicItem, type MusicPart, type MusicSection, type ProjectState, type Segment, type Slot } from "./api";

export type Coverage = { n: number; total: number };
export type Status = "none" | "part" | "done" | "na";

export type ItemIndex = {
  items: Map<string, MusicItem>;                              // every Index item, and the archives looked up so far
  section: Map<string, MusicSection>;                         // item id -> its section
  category: Map<string, Category>;                            // item id, and category id -> the category
  byCue: Map<string, { item: MusicItem; part: MusicPart }>;  // cue id -> the Index item and part it belongs to
  music: MusicSection[];                                      // the music's sections, in mission order
};

/** `archives`: the archives opened or listed so far (All Archives items, fetched one by one). They are found by
    id, but a bank goes by the Index item it is a part of, never by an archive that also holds it. */
export function indexItems(index: Index | null, archives: Record<string, MusicItem> = {}): ItemIndex {
  const idx: ItemIndex = { items: new Map(), section: new Map(), category: new Map(), byCue: new Map(), music: [] };
  for (const c of index?.categories ?? []) {
    idx.category.set(c.id, c);
    if (c.id === "music") idx.music = c.sections;
    for (const s of c.sections) for (const it of s.items) {
      idx.items.set(it.id, it);
      idx.section.set(it.id, s);
      idx.category.set(it.id, c);
      for (const p of it.parts) if (!idx.byCue.has(p.cue)) idx.byCue.set(p.cue, { item: it, part: p });
    }
  }
  for (const it of Object.values(archives)) {
    idx.items.set(it.id, it);
    const c = it.category ? idx.category.get(it.category) : undefined;
    if (c) idx.category.set(it.id, c);
  }
  return idx;
}

/** A piece of music, a transition or a stinger: what has slots to count, parts with a length, and things around it. */
export const isMusicItem = (item: MusicItem) => item.kind === "music" || item.kind === "transition" || item.kind === "stinger";

/** The slots that count for an item: all of a piece of music; for a transition or stinger only those no music plays
 * (the rest change with that music). A bank's sounds aren't listed: see itemCoverage. */
export function counted(item: MusicItem, part?: MusicPart): string[] {
  const parts = part ? [part] : item.parts;
  const all = parts.flatMap((p) => (item.kind === "transition" || item.kind === "stinger" ? p.own : p.targets));
  return [...new Set(all)];
}

/** A music segment's cue points as a build writes them (core patch.py). The game keeps one Entry and one Exit per
    segment, so every slot in it shares them. With Fit timing on any of its new audio: Entry 0 and Exit where the
    longest of that ends; else the original's. `longest`: where the segment's longest new audio ends, as far as a
    cue point can go (null: none). `slots`: how many slots share them. `others`: the longest fitted new audio of the
    slots other than `but` (0: none), for an editor that changes that one's length. */
export function segmentCues(seg: Segment, a: Record<string, Assignment>, but?: string) {
  const slots = seg.stems.flatMap((st) => st.slots).filter((s) => !s.unused && !s.absent);
  const mine = slots.flatMap((s) => {
    const x = a[s.source];
    return x && !x.silence && x.duration_ms != null ? [{ source: s.source, ms: x.duration_ms, fit: x.fit_timing }] : [];
  });
  const fitted = mine.filter((m) => m.fit);
  const fit = fitted.length > 0;
  return {
    fit, autoEntry: fit ? 0 : seg.entry_ms ?? 0, autoExit: fit ? Math.max(...fitted.map((m) => m.ms)) : seg.exit_ms ?? seg.duration_ms,
    longest: mine.length ? Math.max(...mine.map((m) => m.ms)) : null, slots: slots.length,
    others: Math.max(0, ...fitted.filter((m) => m.source !== but).map((m) => m.ms)),
  };
}

/** Said where a segment's cue points are set, when more than one slot shares them. */
export const sharedCues = (n: number) => plural(n, { one: "Only this slot uses these cue points", other: "All # slots in this segment share these cue points" });

export function coverage(sources: string[], a: Record<string, Assignment>): Coverage {
  return { n: sources.filter((s) => a[s]).length, total: sources.length };
}

/** How much of an item, or of one of its parts, is replaced. Music counts its slots. A bank has too many sounds to
    list, so the project says how many of them are replaced (in_banks) and the part how many there are. */
export function itemCoverage(item: MusicItem, project: ProjectState | null, part?: MusicPart): Coverage {
  if (!project) return { n: 0, total: 0 };
  const music = coverage(counted(item, part), project.assignments);
  for (const p of part ? [part] : item.parts) {
    if (p.kind !== "bank") continue;
    music.n += project.in_banks[p.cue] ?? 0;
    music.total += p.count ?? 0;
  }
  return music;
}

export function statusOf(c: Coverage): Status {
  if (!c.total) return "na";
  return c.n === 0 ? "none" : c.n >= c.total ? "done" : "part";
}

/** A status in words: whether something plays the original or a replacement. */
export const COVERAGE: Record<Status, string> = { none: t`Original`, part: t`Partly replaced`, done: t`Replaced`, na: "" };

export type Clash = { item: MusicItem; part: MusicPart; next: MusicItem[]; open: string[] };

let lastClashes: { idx: ItemIndex; a: Record<string, Assignment>; out: Clash[] } | null = null;

/** Transitions that still play the original between two replaced pieces of music, and stingers that still play
 * it over replaced music. An original transition into original music is not a clash. Worked out again only when
 * the project's assignments change: the Editor's list and the open item's head ask on every render (a selection's
 * move cost 6 ms of it on a slow PC). */
export function clashes(idx: ItemIndex, a: Record<string, Assignment>): Clash[] {
  if (lastClashes?.idx === idx && lastClashes.a === a) return lastClashes.out;
  const touched = (id: string) => !!id && !!idx.items.get(id)?.targets.some((t) => a[t]);
  const out: Clash[] = [];
  for (const s of idx.music) {
    if (s.unused) continue;
    for (const it of s.items) {
      if (it.kind === "music") continue;
      for (const part of it.parts) {
        const open = part.own.filter((t) => !a[t]);
        if (!open.length) continue;
        const hits = part.links.filter(([f, t]) => (part.kind === "stinger" ? touched(f) : touched(f) && touched(t)));
        if (!hits.length) continue;
        const next = [...new Set(hits.flat())].filter(Boolean).map((id) => idx.items.get(id)!).filter(Boolean);
        out.push({ item: it, part, next, open });
      }
    }
  }
  lastClashes = { idx, a, out };
  return out;
}

const isBank = (cue: string) => cue.startsWith("bank:") || cue.startsWith("streams:");

/** The banks the project lists (an archive's loose streams count as one), each with the listed item it is in. The
    core never lists a bank twice (`library_add`); this says where one already is. */
export function listedBanks(idx: ItemIndex, library: string[]): Map<string, MusicItem> {
  const out = new Map<string, MusicItem>();
  for (const id of library) {
    const it = idx.items.get(id);
    for (const p of it?.parts ?? []) if (isBank(p.cue) && !out.has(p.cue)) out.set(p.cue, it!);
  }
  return out;
}

/** The listed item that has every bank of this sound set or archive already (a weapon's set and its archive, two
    archives with the same bank), or null: adding it would only show the same sounds twice. Music goes by its cues,
    so it is never held. */
export function heldBy(banks: Map<string, MusicItem>, item: MusicItem): MusicItem | null {
  if (!item.parts.length || !item.parts.every((p) => isBank(p.cue))) return null;
  const owners = item.parts.map((p) => banks.get(p.cue));
  return owners.every((o) => o && o.id !== item.id) ? owners[0]! : null;
}

/** An item as the Editor's list shows it, telling an archive from the sound set it is named after. An archive
    called by its ID (`id_name`) says so already. */
export const listName = (it: MusicItem) => {
  const { full, archive } = it;
  return archive && !it.id_name ? t`${full} (archive ${archive})` : full;
};

/** "Terminids ▸ Exploring", "Weapons ▸ AC-8 Autocannon": an item with where it is in the Index. */
export function where(idx: ItemIndex, item: MusicItem) {
  const s = idx.section.get(item.id), c = idx.category.get(item.id);
  const group = c && c.id !== "music" ? (s && s.name !== c.name ? `${c.name} ▸ ${s.name}` : c.name) : s?.name;
  return group && (item.role || !isMusicItem(item)) ? `${group} ▸ ${item.name}` : item.name;
}

/** The colour a category's tags are drawn in: its hue, at the lightness and strength the theme sets (styles.css,
    --tag-l and --tag-c). */
export const hueOf = (idx: ItemIndex, category: string | undefined) => (category ? idx.category.get(category)?.hue : undefined);

const SAME_NAMED = 3; // the places a warning about the same sound names, before "and 107 more banks"

/** What Isolate Audio can't do for slots whose Sound other banks have too (`sound_banks`, the first of them in
    `sound_in`): the game plays those copies as one Sound, so they get the new audio as well. The warning names the
    first places as the Index does and counts the other banks; null when no slot's Sound is anywhere else. */
export function sameSoundWarning(idx: ItemIndex, slots: Slot[]): string | null {
  const copied = slots.filter((s) => (s.sound_banks ?? 0) > 0);
  if (!copied.length) return null;
  const ids = [...new Set(copied.flatMap((s) => s.sound_in ?? []))];
  const names: string[] = [], named = new Set<string>(); // the Index names shown, and the banks they stand for
  for (const id of ids) {
    const name = idx.byCue.get(id)?.item.full;
    if (!name || (!names.includes(name) && names.length === SAME_NAMED)) continue;
    if (!names.includes(name)) names.push(name);
    named.add(id);
  }
  // the banks in all: one slot counts them; several, by the banks they list, when each lists all of its own (null:
  // more than listed, "other banks" uncounted)
  const total = copied.length === 1 ? copied[0].sound_banks ?? 0
    : copied.every((s) => (s.sound_in?.length ?? 0) >= (s.sound_banks ?? 0)) ? ids.length : null;
  const rest = total === null ? null : total - named.size;
  const tail = rest === null ? t`other banks` : rest <= 0 ? null
    : names.length ? plural(rest, { one: "# more bank", other: "# more banks" }) : plural(rest, { one: "# other bank", other: "# other banks" });
  const places = andList(tail ? [...names, tail] : names);
  if (slots.length === 1) {
    return names.length + Math.max(0, rest ?? 2) === 1 ? t`Isolate Audio can't keep the Original in ${places}, which has this same sound.`
      : t`Isolate Audio can't keep the Original in ${places}, which have this same sound.`;
  }
  const sounds = copied.length;
  return plural(sounds, {
    one: `Isolate Audio can't keep the Original in ${places}, where # of these sounds also plays.`,
    other: `Isolate Audio can't keep the Original in ${places}, where # of these sounds also play.`,
  });
}
