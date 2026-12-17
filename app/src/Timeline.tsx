import { useEffect, useMemo, useRef, useState } from "react";
import { t } from "@lingui/core/macro";
import { audioUrl, type Cue, type Curve } from "./api";
import { audible, rowName, rowsOf, SILENCE_NAME, SILENCE_TIP, silenceKind } from "./CueView";
import { useLiveGain } from "./gain";
import { throughHead, throughSeek, type Through } from "./PlayThrough";
import { player, usePlayer, type PlayedAt } from "./player";
import { SlotFacts } from "./Inspector";
import { segmentCues, sharedCues } from "./music";
import { ResizeEdge, useStoredHeight } from "./Resize";
import { useEditor } from "./store";
import { finePeaks, usePeaks, useWaveZoom, useWheelZoom, WaveScroll, Waveform, WaveZoom, type Marker } from "./Waveform";
import { curveLines, WaveEditor, type EditCues } from "./WaveEditor";
import { CopyIcon, PencilIcon } from "./Icons";

/** The selected slot as two waveforms on one time scale: the original above, the replacement below, with the
    segment's entry and exit cue points. The replacement's can be dragged; the original's show where the game's sit.
    The Library has the original alone. A click plays from that spot (the slot's row has the play buttons). Both
    share one level scale and are drawn at the Make-Up Gain the mod plays them at (past full scale in red), following
    the slider while it moves, so the new audio can be set as loud as the original by eye.

    While the cue plays through (`through`), the playhead shows where the play-through is in this slot's audio, and a
    click on a waveform moves the play-through to that spot.

    `cue` and `source` show a slot of another cue than the tab's (the Soundtrack's segment), else the tab's own cue
    and its selected slot. */
const HEIGHT = 210;
const HEIGHT_ONE = 190; // the Library's: the game's waveform under the slot's facts
const MIN_SPAN = 20;    // ms: the closest the time zoom goes
// the cue points' names, on the flags
const ENTRY = t({ message: "Entry", comment: "A music segment's Entry cue point (Wwise term): where the segment counts as started" });
const EXIT = t({ message: "Exit", comment: "A music segment's Exit cue point (Wwise term): where the next segment starts" });
// what the cue points do, in the flags' tooltips
const ENTRY_ABOUT = t`The segment counts as started here. Audio before it plays under the end of the segment before`;
const EXIT_ABOUT = t`The next segment starts here. Audio after it rings out over the next one`;
const ENTRY_DRAG = t`The segment counts as started here. Audio before it plays under the end of the segment before. Drag to move it`;
const EXIT_DRAG = t`The next segment starts here. Audio after it rings out over the next one. Drag to move it`;

/** A clip's curves as one line, [ms, level] with 1 as mixed: a volume curve takes away from 1, and fades scale that. */
function curveLine(c: Curve): number[][] {
  const at = (points: number[][] | undefined, ms: number, none: number) => {
    if (!points?.length) return none;
    const i = points.findIndex((p) => p[0] >= ms);
    if (i <= 0) return points[i === 0 ? 0 : points.length - 1][1];
    const [x0, y0] = points[i - 1], [x1, y1] = points[i];
    return y0 + ((ms - x0) / (x1 - x0)) * (y1 - y0);
  };
  const times = [...new Set([...(c.volume ?? []), ...(c.fade_in ?? []), ...(c.fade_out ?? [])].map((p) => p[0]))].sort((a, b) => a - b);
  return times.map((ms) => [ms, Math.max(0, (1 + at(c.volume, ms, 0)) * at(c.fade_in, ms, 1) * at(c.fade_out, ms, 1))]);
}

/** The button on a lane's label that opens the Waveform Suite on that audio. */
function EditButton({ onClick, original }: { onClick: () => void; original: boolean }) {
  return (
    <button className="tl-edit" onClick={onClick}
      data-tip={original ? t`Edit the original in the Waveform Suite` : t`Trim, split, move and fade in the Waveform Suite`}
      aria-label={t`Waveform Suite`} data-tip-more={original ? t`The result becomes the new audio of the slot` : undefined}><PencilIcon /></button>
  );
}

/** Left of the pencil: copies that waveform's audio, to paste into slots or the Waveform Suite. Without one, an
    empty spot of its size keeps the pencils of both lanes in line. */
function CopyButton({ onClick, original }: { onClick?: () => void; original: boolean }) {
  if (!onClick) return <span className="tl-edit-gap" aria-hidden="true" />;
  return (
    <button className="tl-edit tl-copy" onClick={onClick} aria-label={original ? t`Copy Original Audio` : t`Copy New Audio`}
      data-tip={original ? t`Copy the original audio` : t`Copy the new audio`} data-tip-more={t`Paste it into other slots, or into the Waveform Suite`}><CopyIcon /></button>
  );
}

export function Timeline({ room, through, at, cue: given, source: picked }: {
  room: () => number; through: Through | null; at: PlayedAt | null; cue?: Cue; source?: string | null;
}) {
  const editor = useEditor();
  const { project, revision, actions, readOnly, scope } = editor;
  const cue = given ?? editor.cue;
  const selected = given ? (picked ? [picked] : []) : editor.selected;
  const [h, setH] = useStoredHeight(`audiodiver.waveHeight${readOnly ? ".libraryFacts" : ""}`, readOnly ? HEIGHT_ONE : HEIGHT);
  const p = usePlayer();
  const rows = useMemo(() => (cue ? rowsOf(cue.segments_detail) : []), [cue]);
  const row = selected.length === 1 ? rows.find((r) => r.slot.source === selected[0]) : undefined;
  const source = row?.slot.source ?? null;
  const a = source && !readOnly ? project?.assignments[source] : undefined;
  // drawn at the Make-Up Gain the mod plays them at, and at the one being set while the slider moves: the new
  // audio at its own, the original at the gain on it while the slot has no new audio
  const live = useLiveGain(readOnly ? null : source);
  const mineDb = audible(a) ? live ?? a!.gain_db : 0;
  const gameDb = !a && source && !readOnly ? live ?? project?.gains[source] ?? 0 : 0;
  const none = !!(row?.slot.absent || row?.slot.added); // "No audio", or a new take: no original to draw
  const gameWave = usePeaks("vanilla", none ? null : source);
  // what plays in the slot: trimming, moving, splitting and fading are in the Waveform Suite (WaveEditor.tsx)
  const mineWave = usePeaks("project", audible(a) && a!.exists ? source : null, String(revision));
  const [editing, setEditing] = useState<"original" | "mine" | null>(null);
  useEffect(() => setEditing(null), [source]);
  // both on one time scale, the longer one across the full width; one zoom for both, from the controls at the right,
  // and once zoomed in, finer peaks take over as they come
  // the cue points belong to the segment, so its takes share one scale too: the longest new audio fits, and an
  // Exit past the end of a shorter take still shows
  const segCues = row?.seg.segment && project && audible(a) ? segmentCues(row.seg, project.assignments) : null;
  const span = Math.max(gameWave.peaks?.duration_ms ?? 0, mineWave.peaks?.duration_ms ?? 0, segCues?.longest ?? 0, 1);
  const zoom = useWaveZoom(span, MIN_SPAN, source);
  const fineGame = finePeaks(zoom, gameWave.peaks?.duration_ms), fineMine = finePeaks(zoom, mineWave.peaks?.duration_ms);
  const gameFine = usePeaks("vanilla", fineGame && !none ? source : null, "", fineGame);
  const mineFine = usePeaks("project", fineMine && audible(a) && a!.exists ? source : null, String(revision), fineMine);
  const game = gameFine.peaks ?? gameWave.peaks, mine = mineFine.peaks ?? mineWave.peaks;
  const waves = useRef<HTMLDivElement>(null);
  useWheelZoom(waves, zoom, !!source);
  const heardMs = a?.duration_ms ?? mine?.duration_ms; // how long the new audio plays
  const curve = useMemo(() => (row?.slot.curve ? curveLine(row.slot.curve) : undefined), [row?.slot.curve]);
  // the Waveform Suite's volume curves, over the new audio they shape
  const lines = useMemo(() => (audible(a) ? curveLines(a!.blocks) : undefined), [a]);
  if (!row || !source) return null;

  const { seg } = row;
  const what = rowName(row);
  // what plays in the slot follows the curve, unless the project drops it; the original lane always shows the game's
  const dropped = !readOnly && !!project?.curves_off.includes(source);
  const gameCurve = a || !dropped ? curve : undefined, mineCurve = dropped ? undefined : curve;
  const view = { spanMs: zoom.span, fromMs: zoom.from, zoomY: zoom.y };
  const kGame = `vanilla:${source}`, kMine = `project:${source}`;
  // the play-through that plays in this tab, and how far it is
  const playing = through && p.key === through.key ? through : null;
  const now = p.time * 1000;
  const head = (k: string, yours: boolean, lengthMs?: number) =>
    (p.key === k ? now : playing ? throughHead(playing, now, source, yours, lengthMs) : null);
  /** A click on a waveform: while the cue plays through, the play-through goes to that spot of this slot; otherwise
      (or when the play-through never plays that spot) the slot itself plays from there. */
  const seek = (kind: "vanilla" | "project", ms: number) => {
    const to = playing ? throughSeek(playing, now, source, kind === "project", ms) : null;
    if (to !== null && playing) { player.seek(to / playing.duration_ms); return; }
    player.playFrom(kind === "vanilla" ? kGame : kMine, audioUrl(kind, source, kind === "project" ? String(revision) : ""), ms / 1000, undefined,
      kind === "vanilla" ? t`${what} · original` : t`${what} · replaced`, at ?? { scope, itemId: null, cueId: cue?.id ?? null, source });
  };

  const hasCues = !!seg.segment;
  const o = project?.segment_overrides[seg.segment] ?? {};
  // what the build writes, the same for every slot of the segment: with Fit timing on any of its new audio, Entry 0
  // and Exit where the longest of that ends, unless a cue point overrides it
  const fit = segCues?.fit ?? a?.fit_timing ?? true;
  const autoEntry = segCues?.autoEntry ?? (fit ? 0 : seg.entry_ms ?? 0);
  const autoExit = segCues?.autoExit ?? (fit ? heardMs ?? 0 : seg.exit_ms ?? seg.duration_ms);
  const entry = o.entry_marker ?? autoEntry;
  const exit = o.exit_marker ?? autoExit;
  const shared = segCues && segCues.slots > 1 ? sharedCues(segCues.slots) : null;
  const also = (about: string) => (shared ? `${about}. ${shared}` : about);

  const gameMarkers: Marker[] = hasCues && seg.exit_ms != null
    ? [{ id: "entry", ms: seg.entry_ms ?? 0, label: ENTRY, about: ENTRY_ABOUT }, { id: "exit", ms: seg.exit_ms, label: EXIT, about: EXIT_ABOUT }] : [];
  const myMarkers: Marker[] = hasCues && heardMs
    ? [{ id: "entry", ms: entry, label: ENTRY, about: also(ENTRY_DRAG), draggable: true, min: 0, max: exit - 50 },
       { id: "exit", ms: exit, label: EXIT, about: also(EXIT_DRAG), draggable: true, min: entry + 50, max: segCues?.longest ?? heardMs }] : [];

  const commit = (id: string, ms: number, how: "drag" | "key") => {
    // a drag that ends near the automatic spot snaps back onto it, clearing the override; a key's 10 ms step never does
    const near = (x: number, y: number) => how === "drag" && Math.abs(x - y) < 15;
    const e = id === "entry" ? (near(ms, autoEntry) ? null : ms) : o.entry_marker ?? null;
    const x = id === "exit" ? (near(ms, autoExit) ? null : ms) : o.exit_marker ?? null;
    actions.segmentOverride(seg.segment, e, x);
  };
  // the Waveform Suite on this slot; in a music segment, with its cue points
  const others = project ? segmentCues(seg, project.assignments, source) : null;
  const editCues: EditCues | undefined = hasCues && cue ? { cue: cue.id, segment: seg.segment, fit: a?.fit_timing ?? true,
    othersMs: others?.others ?? 0, slots: others?.slots ?? 1, gameEntry: seg.entry_ms ?? 0,
    gameExit: seg.exit_ms ?? seg.duration_ms, entry: o.entry_marker ?? null, exit: o.exit_marker ?? null } : undefined;

  return (
    <section className={`timeline${readOnly ? " one" : ""}`} aria-label={t`Waveforms`} style={{ height: h ?? (readOnly ? HEIGHT_ONE : HEIGHT) }}>
      <ResizeEdge edge="top" label={t`Resize the waveforms`} min={readOnly ? 120 : 140} max={room} onResize={(v) => setH(v)} onReset={() => setH(readOnly ? HEIGHT_ONE : HEIGHT)} />
      {readOnly && <SlotFacts row={row} />}
      <div className="tl-body zoom-grid">
        <div className="tl-rows" ref={waves}>
          <div className="tl-row">
            {!readOnly && <span className="tl-edit-at">
              <CopyButton original onClick={!none && game ? () => actions.copySlots([source], { [source]: what }, true, false) : undefined} />
              <span className="tl-edit-col">{project && !none && game && <EditButton original onClick={() => setEditing("original")} />}</span></span>}
            <div className="tl-wave">
            <Waveform peaks={game} {...view} tone="game" markers={gameMarkers} playheadMs={head(kGame, false, game?.duration_ms)} gainDb={gameDb} curve={gameCurve}
              activeFrom={hasCues ? seg.entry_ms ?? 0 : undefined} activeTo={hasCues ? seg.exit_ms ?? undefined : undefined}
              onSeek={none ? undefined : (ms) => seek("vanilla", ms)}
              label={row.slot.added ? t`A new take has no original` : row.slot.absent ? t`Not in the installed game files` : t`Loading the original…`}
              error={gameWave.error} onRetry={gameWave.retry} />
            </div>
          </div>
          {!readOnly && (
            <div className="tl-row">
              <span className="tl-edit-at">
                <CopyButton original={false} onClick={a && (a.silence || a.exists) ? () => actions.copySlots([source], { [source]: what }) : undefined} />
                <span className="tl-edit-col">{(!a || (audible(a) && a.exists)) && <EditButton original={false} onClick={() => setEditing("mine")} />}</span></span>
              <div className="tl-wave">
              {a?.silence ? (
                <div className="wave placeholder">{`${SILENCE_NAME[silenceKind(a)]}: ${SILENCE_TIP[silenceKind(a)]}`}</div>
              ) : a?.exists ? (
                <Waveform peaks={mine} {...view} tone="mine" markers={myMarkers} playheadMs={head(kMine, true, mine?.duration_ms)} gainDb={mineDb} curve={mineCurve} lines={lines}
                  activeFrom={hasCues ? entry : undefined} activeTo={hasCues ? exit : undefined}
                  onSeek={(ms) => seek("project", ms)}
                  onMarkerCommit={commit} label={t`Reading the new audio…`} error={mineWave.error} onRetry={mineWave.retry} />
              ) : (
                <div className="wave placeholder">{a ? t`File missing` : t`Not replaced`}</div>
              )}
              </div>
            </div>
          )}
        </div>
        <WaveZoom zoom={zoom} foot={zoom.x > 1 ? <WaveScroll zoom={zoom} /> : null} />
      </div>
      {editing && <WaveEditor what={what} cues={editCues} onClose={() => setEditing(null)}
        tracks={[{ source, name: what, original: editing === "original" }]} />}
    </section>
  );
}
