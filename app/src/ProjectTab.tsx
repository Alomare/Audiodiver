import { useEffect, useRef, useState } from "react";
import { plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { call, fmtBytes, fmtWhen, iconUrl, nameProblem, type Icon, type IconFrame } from "./api";
import { confirm } from "./Confirm";
import { CloseIcon, FolderIcon, ImportIcon, LoadingIcon } from "./Icons";
import { ModOptions } from "./ModOptions";
import { NoProjectCard, Page, useDraft } from "./Page";
import { copyText, fullPath, pickFolder, reveal } from "./platform";
import { TabChecks } from "./SettingsTab";
import { useEditor, useShownTabs } from "./store";
import { motionMs } from "./theme";
import { nav } from "./nav";
import { Help, WikiLink } from "./WikiLinks";
import { rangeVars } from "./range";

const FRAME_KEYS: (keyof IconFrame)[] = ["border", "border_color", "radius", "color"];
const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/** The radio filter of each voice, on or off, and whether the voices without it are turned down to about the radio's
    level. These work without new audio, so a mod can be just this. */
function RadioFilters() {
  const { project, actions } = useEditor();
  if (!project) return null;
  const off = project.radio_off;
  const voices: [string, string, string?][] = [
    ["mission_control", t`Mission Control`], ["admiral", t`The Admiral`], ["eagle", t`Eagle-1`], ["pelican", t`Pelican-1`],
    ["helldivers", t`Helldivers`, t`Your Helldiver, teammates on the radio, and anyone in a vehicle`],
  ];
  const set = (voice: string, filtered: boolean) => actions.settings({ radio_off: filtered ? off.filter((v) => v !== voice) : [...off, voice] });
  const nothingElse = !Object.keys(project.assignments).length && !project.texts.length;
  return (
    <section className="set-sec">
      <h2><Trans>Radio Filter</Trans> <Help tip={t`The radio sound isn't in the voice files, so new audio on these voices goes through it too.`} page="volume#radio-filter" /></h2>
      <p className="set-note"><Trans>These voices play through a radio effect, new audio included. Turn it off to hear a voice clean, in every language.</Trans></p>
      <div className="radio-list">
        {voices.map(([id, name, about]) => {
          const filtered = !off.includes(id);
          return (
            <div key={id} className="radio-row">
              <span className="radio-voice">{name}{about && <small>{about}</small>}</span>
              <div className="segmented" role="radiogroup" aria-label={name}>
                {[[true, t({ message: "On", comment: "The radio filter of a voice is on" })], [false, t({ message: "Off", comment: "The radio filter of a voice is off" })]].map(([value, label]) => (
                  <button key={label as string} role="radio" aria-checked={filtered === value} className={filtered === value ? "on" : ""}
                    onClick={() => { if (filtered !== value) set(id, value as boolean); }}>{label}</button>
                ))}
              </div>
            </div>
          );
        })}
      </div>
      {off.length > 0 && <>
        <label className="check">
          <input type="checkbox" checked={project.radio_quieter} onChange={(e) => actions.settings({ radio_quieter: e.target.checked })} />
          <span><Trans>Turn these voices down to the radio's level</Trans> <Help tip={t`Without the filter, voices come out louder.`} page="volume#radio-filter" /></span>
        </label>
        <p className="set-note"><Trans>Only one mod can change radio filters. If another mod also carries the Init bank, the last one in the load order wins.</Trans>
          {nothingElse && <>{" "}<Trans>A mod can be just this, with no new audio.</Trans> <button className="link-inline" onClick={() => nav.go("build")}>{t`Build Tab`}</button></>}</p>
      </>}
    </section>
  );
}

/** The Project tab: what the mod is (its name, description, icon and id), the tabs it shows, and where its files
    are (its folder, the files nothing uses, and packs), with Import Patches and Close Project beside the title. Build
    keeps how the ZIP is made. With no project open: New, Open and the recent projects. */
export function ProjectTab() {
  const { project, actions } = useEditor();
  const buttons = project && <>
    {project.game === "hd2" && <button className="btn" onClick={() => actions.importPatch()}
      data-tip={t`Import the audio, added sounds and text of a mod into this project`}
      data-tip-more={t`A ZIP, .7z, .rar or .patch_0 file, such as a mod made with another tool`}><ImportIcon /><Trans>Import Patches</Trans></button>}
    <button className="btn" onClick={actions.closeProject} data-tip={t`Close the project`} data-tip-cmd="closeProject"><CloseIcon /><Trans>Close Project</Trans></button>
  </>;
  return (
    <Page title={t({ message: "Project", comment: "Title of the Project tab" })} wide actions={buttons}
      lead={<><Trans>Projects are folders containing the mod and all associated files.</Trans>{" "}
        <Help tip={t`The project file records what the mod replaces and with which files. Audiodiver keeps what it makes for the project beside that file`} page="project-folders" /></>}>
      {project ? <ProjectPage key={project.path} />
        : <div className="proj-none">
          <NoProjectCard text={t`Create or open a project, or open a pack.`} recent={false} />
          <RecentProjects />
        </div>}
    </Page>
  );
}

type Info = { path: string; exists: boolean; readable: boolean; name: string; modified: number | null };
const fileName = (path: string) => path.split(/[\\/]/).pop()!.replace(/\.audi$/i, "");

/** The projects opened before, newest first: each opens with a click, shows its folder, or leaves the list (the
    file stays). A row says when its file was last changed, or that it is gone or can't be read. Nothing shows until
    a project has been made or opened. */
function RecentProjects() {
  const { recent, actions, opening } = useEditor();
  const [info, setInfo] = useState<Record<string, Info>>({});
  const [leaving, setLeaving] = useState<string[]>([]); // rows folding away after their ✕
  const forget = (path: string) => {
    setLeaving((l) => [...l, path]);
    setTimeout(() => { actions.forgetRecent(path); setLeaving((l) => l.filter((p) => p !== path)); }, motionMs(160));
  };

  // the list says whether each file is still there, and shows the mod's name rather than the file's
  useEffect(() => {
    if (!recent.length) return;
    let live = true;
    call<Info[]>("projects_info", { paths: recent })
      .then((list) => { if (live) setInfo(Object.fromEntries(list.map((i) => [i.path, i]))); })
      .catch(() => { /* the list still works from the paths alone */ });
    return () => { live = false; };
  }, [recent]);

  if (!recent.length) return null;
  return (
    <section className="set-sec recent" aria-label={t`Recent projects`}>
      <h2><Trans>Recent projects</Trans></h2>
      <ul>
        {recent.map((path) => {
          const i = info[path];
          const name = i?.name ?? fileName(path);
          const missing = i ? !i.exists : false;
          const unreadable = !!i && i.exists && !i.readable;
          const gone = leaving.includes(path);
          return (
            <li key={path} className={`recent-row${missing || unreadable ? " missing" : ""}${gone ? " leaving" : ""}`} inert={gone}>
              <button className="recent-open" disabled={missing} onClick={() => actions.openProject(path)}>
                <span className="recent-name">{name}</span>
                <span className="recent-path" data-tip={path} data-tip-clip>{path}</span>
              </button>
              <span className="recent-when" data-tip={missing ? t`Moved, renamed or deleted` : unreadable ? t`Not an Audiodiver project, or damaged` : undefined}>
                {opening === path ? <span className="recent-opening"><LoadingIcon /><Trans>Opening</Trans></span>
                  : missing ? t`Not found` : unreadable ? t`Can't be read` : fmtWhen(i?.modified)}</span>
              <span className="recent-tools">
                <button className="x" aria-label={t`Show ${name} in folder`} disabled={missing}
                  onClick={() => reveal(path)} data-tip={t`Show in folder`}><FolderIcon /></button>
                <button className="x" aria-label={t`Remove ${name} from this list`} onClick={() => forget(path)}
                  data-tip={t`Remove from this list`} data-tip-more={t`The file stays where it is`}>✕</button>
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function ProjectPage() {
  const { project, actions, jobs } = useEditor();
  const shown = useShownTabs();
  const p = project!;
  const busy = Object.values(jobs).some((j) => j.state === "running"); // the folder's files may be changing
  // what is on disk now: an image deleted since the last change shows as a problem here at once
  useEffect(() => { actions.refresh(); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const [name, setName] = useDraft(p.name);
  const [description, setDescription] = useDraft(p.description);
  const [authors, setAuthors] = useDraft(p.authors.join(", "));
  const [icon, setIcon] = useState<Icon>(p.icon);
  const savedIcon = JSON.stringify(p.icon);
  const latest = useRef(icon);
  latest.current = icon;
  // The saved icon changed (a save came back, an undo, a picked image). The form follows it, unless something newer
  // is on its way or being edited here: a later save, a colour being tried, a slider being dragged. Without this,
  // quick steps on a slider's arrow keys would be taken back one by one as their saves came in.
  const saving = useRef({ count: 0, sent: savedIcon, saved: savedIcon }); // saves on their way, what the last one carried, what was saved before
  useEffect(() => {
    const s = saving.current, now = JSON.stringify(latest.current);
    if (!s.count && (now === s.saved || now === s.sent)) setIcon(p.icon);
    s.saved = savedIcon;
  }, [savedIcon]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = (fields: Record<string, unknown>) => actions.settings(fields);
  const saveName = () => { if (name.trim() && name.trim() !== p.name) save({ name: name.trim() }); else setName(p.name); };
  /** Saves the icon as it is being edited (or `next`), when it differs from the saved one, or from the one a save
      that is still on its way carries. */
  const saveIcon = (next: Icon = latest.current) => {
    setIcon(next);
    const s = saving.current, to = JSON.stringify(next);
    if (to === (s.count ? s.sent : savedIcon)) return;
    s.sent = to;
    s.count++;
    save({ icon: next }).finally(() => { s.count--; });
  };
  const problem = nameProblem(name);
  // the icon's full frame while it is edited: the saved one's, with what has been changed since on top
  const frame = { ...p.icon_frame, ...Object.fromEntries(FRAME_KEYS.filter((k) => k in icon).map((k) => [k, icon[k]])) } as IconFrame;

  return (
    <div className="bld">
      <div className="bld-main">
        {/* a new project: the first step is on other tabs */}
        {shown.includes("editor") && !p.library.length && !Object.keys(p.assignments).length && (
          <p className="info-box"><Trans>Nothing in the project yet. Add music or sounds from
            the <button className="link-text" onClick={() => nav.go("library")}>Library</button>, then replace them on
            the <button className="link-text" onClick={() => nav.go("editor")}>Audio</button> tab.{" "}
            <WikiLink page="first-mod" about={t`A first mod`}>A first mod, step by step</WikiLink></Trans></p>
        )}
        <section className="set-sec">
          <h2><Trans>Name and description</Trans></h2>
          <label className="field">
            <span className="field-label"><Trans>Name</Trans> <Help tip={t`Choose it before sharing. Mod managers keep the name from the first import. Leave out the version.`} page="build-and-install#name-and-description" /></span>
            <input value={name} maxLength={80} spellCheck={false} aria-invalid={!!problem} onChange={(e) => setName(e.target.value)} onBlur={saveName}
              onKeyDown={(e) => {
                if (e.key === "Enter") e.currentTarget.blur();
                else if (e.key === "Escape") { setName(p.name); requestAnimationFrame(() => e.currentTarget?.blur()); }
              }} />
            {problem && <small className="bad">{problem}</small>}
          </label>
          <label className="field">
            <span className="field-label"><Trans>Description</Trans> <Help tip={t`Optional. Shown with the mod in the mod manager.`} page="build-and-install#name-and-description" /></span>
            <textarea rows={3} value={description} onChange={(e) => setDescription(e.target.value)}
              onBlur={() => { if (description.trim() !== p.description) save({ description }); }} />
          </label>
          {p.game === "hd1" && (
            <label className="field">
              <span className="field-label"><Trans>Authors</Trans> <Help tip={t`Optional. Names separated by commas, shown with the mod in Obsidian.`} page="helldivers-1#obsidian" /></span>
              <input value={authors} maxLength={600} spellCheck={false} onChange={(e) => setAuthors(e.target.value)}
                onBlur={() => {
                  const list = authors.split(",").map((a) => a.trim()).filter(Boolean);
                  if (list.join(", ") !== p.authors.join(", ")) save({ authors: list }); else setAuthors(p.authors.join(", "));
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") e.currentTarget.blur();
                  else if (e.key === "Escape") { setAuthors(p.authors.join(", ")); requestAnimationFrame(() => e.currentTarget?.blur()); }
                }} />
            </label>
          )}
        </section>

        <ModOptions />

        {p.game === "hd1" && <ObsidianId />}

        {/* a Helldivers 1 mod has no icon, its id comes from the project, it has no radio voices and its tabs are set */}
        {p.game === "hd2" && <>
        <IconEditor icon={icon} frame={frame} setIcon={setIcon} saveIcon={saveIcon} />

        <ModId />

        <RadioFilters />

        <section className="set-sec">
          <h2><Trans>Tabs</Trans> <Help tip={t`Hide the tabs this mod doesn't use, such as all but Text for a subtitle mod. What was changed in a hidden tab stays in the mod. A new project starts with the tabs Settings ▸ System shows.`} page="how-audiodiver-works#tabs" /></h2>
          <TabChecks value={shown} onChange={(tabs) => actions.settings({ tabs })} />
        </section>
        </>}

        <FolderSection busy={busy} />
        <UnusedFiles busy={busy} />

        <section className="set-sec">
          <h2><Trans comment="Heading: exporting the project as a pack">Export</Trans> <Help tip={t`A pack is one .audipack file with the project and all associated files, for moving it to another computer or keeping a copy.`} page="project-folders#packs" /></h2>
          <div className="row-btns">
            <button className="btn" onClick={actions.exportPack} disabled={busy}><Trans>Export as Pack</Trans></button>
          </div>
        </section>
      </div>

      <aside className="bld-side">
        {p.game === "hd2" && <IconPreview preview={same(icon, p.icon) ? undefined : icon} name={name.trim() || p.name}
          description={description.trim()} />}
      </aside>
    </div>
  );
}

const OBSIDIAN_ID = /^[a-z0-9][a-z0-9._-]{0,63}$/;

/** A Helldivers 1 mod's id for Obsidian: copied, changed to the id of a mod made before (the "id" in the
    obsidian.json), or made new. */
function ObsidianId() {
  const { project, actions, quick } = useEditor();
  const p = project!;
  const [draft, setDraft] = useState<string | null>(null); // the id being typed; null while the id shows
  const typed = draft?.trim() ?? "";
  const problem = typed && !OBSIDIAN_ID.test(typed) ? t`Up to 64 lowercase letters, digits, dots, dashes and underscores, such as name.mymod` : null;
  const save = async () => {
    if (!typed || typed === p.mod_id) setDraft(null);
    else if (!problem && await actions.setObsidianId(typed)) setDraft(null);
  };
  return (
    <section className="set-sec">
      <h2><Trans>Mod ID</Trans> <Help tip={t`Obsidian recognises the mod by this ID. While it stays the same, a new build updates the installed mod.`} page="helldivers-1#obsidian" /></h2>
      {draft === null ? (
        <div className="pkg-id">
          <code>{p.mod_id}</code>
          <button className="btn quiet" onClick={() => copyText(p.mod_id, quick, "", t`Copied the mod ID`)}><Trans>Copy</Trans></button>
          <button className="btn quiet" onClick={() => setDraft(p.mod_id)}
            data-tip={t`Use the ID of a mod made before, the "id" in the obsidian.json of that mod`} data-tip-more={t`Obsidian then treats a build as an update to that mod`}><Trans comment="Button: type another mod ID">Change</Trans></button>
          <button className="btn quiet" onClick={() => actions.newModId()}
            data-tip={t`Use this when a copied project becomes a different mod`} data-tip-more={t`The next build installs as a separate mod`}><Trans>Make a New ID</Trans></button>
        </div>
      ) : (
        <div className="field">
          <div className="pkg-id">
            <input value={draft} autoFocus spellCheck={false} aria-label={t`Mod ID`} aria-invalid={!!problem}
              onChange={(e) => setDraft(e.target.value)} onFocus={(e) => e.currentTarget.select()}
              onKeyDown={(e) => {
                if (e.key === "Enter") save();
                else if (e.key === "Escape") setDraft(null);
              }} />
            <button className="btn" onClick={save} disabled={!!problem}><Trans>Save</Trans></button>
            <button className="btn quiet" onClick={() => setDraft(null)}><Trans>Cancel</Trans></button>
          </div>
          {problem && <small className="bad">{problem}</small>}
        </div>
      )}
    </section>
  );
}

const GUID = /^\{?[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}\}?$/i;

/** The mod id: copied, made new, or changed to the id of a mod made before (such as the Guid in its manifest.json),
    so that a build updates that mod. */
function ModId() {
  const { project, actions, quick } = useEditor();
  const p = project!;
  const [draft, setDraft] = useState<string | null>(null); // the id being typed; null while the id shows
  const typed = draft?.trim() ?? "";
  const problem = typed && !GUID.test(typed) ? t`A mod ID looks like this: 613bc667-1b2d-4f5e-8a9b-0c1d2e3f4a5b` : null;
  const save = async () => {
    if (!typed || typed.replace(/[{}]/g, "").toLowerCase() === p.guid) setDraft(null);
    else if (!problem && await actions.setModId(typed)) setDraft(null);
  };
  return (
    <section className="set-sec">
      <h2><Trans>Mod ID</Trans> <Help tip={t`Mod managers recognise the mod by this ID. While it stays the same, a new build updates the installed mod.`} page="build-and-install#mod-id" /></h2>
      {draft === null ? (
        <div className="pkg-id">
          <code>{p.guid}</code>
          <button className="btn quiet" onClick={() => copyText(p.guid, quick, "", t`Copied the mod ID`)}><Trans>Copy</Trans></button>
          <button className="btn quiet" onClick={() => setDraft(p.guid)}
            data-tip={t`Use the ID of a mod made before, such as the Guid in the manifest.json of the mod`} data-tip-more={t`Mod managers then treat a build as an update to that mod`}><Trans comment="Button: type another mod ID">Change</Trans></button>
          <button className="btn quiet" onClick={() => actions.newModId()}
            data-tip={t`Use this when a copied project becomes a different mod`} data-tip-more={t`The next build installs as a separate mod`}><Trans>Make a New ID</Trans></button>
        </div>
      ) : (
        <div className="field">
          <div className="pkg-id">
            <input value={draft} autoFocus spellCheck={false} aria-label={t`Mod ID`} aria-invalid={!!problem}
              onChange={(e) => setDraft(e.target.value)} onFocus={(e) => e.currentTarget.select()}
              onKeyDown={(e) => {
                if (e.key === "Enter") save();
                else if (e.key === "Escape") setDraft(null);
              }} />
            <button className="btn" onClick={save} disabled={!!problem}><Trans>Save</Trans></button>
            <button className="btn quiet" onClick={() => setDraft(null)}><Trans>Cancel</Trans></button>
          </div>
          {problem && <small className="bad">{problem}</small>}
        </div>
      )}
    </section>
  );
}

/** Where the project and the files it uses are: the folder, moving it to another place or into a new folder, and
    collecting files that are outside it. Each action sits in the box that says why it is offered. */
function FolderSection({ busy }: { busy: boolean }) {
  const { project: p, actions, run } = useEditor();
  if (!p) return null;
  const moveTo = async () => {
    const parent = p.folder.replace(/[\\/][^\\/]*$/, "") || p.folder;
    const folder = await pickFolder(parent, t`Choose where to move the project`);
    if (!folder) return;
    const where = await run<{ dest: string; copy: boolean }>("project_move_to", { folder, check: true });
    if (!where) return;
    const dest = where.dest;
    const ok = await confirm({
      title: t`Move the project?`,
      text: (p.own_folder ? t`The project folder moves to ${dest}, with everything in it.`
        : t`The project moves to ${dest}, with the slices, imported audio and builds Audiodiver made for it.`)
        + " " + t`Files you picked from elsewhere stay where they are, and the project still finds them.`
        + (where.copy ? " " + t`That is another drive, so the files are copied there first, which takes a while for a big project.` : ""),
      ok: t`Move`, cancel: t`Keep It Here`,
    });
    if (ok) await actions.moveProject(folder);
  };
  const move = async () => {
    const dest = p.move_to;
    const ok = await confirm({
      title: t`Move the project into a new folder?`,
      text: dest !== null ? t`The project moves to ${dest}, with the slices, imported audio and builds Audiodiver made for it. Files you picked from elsewhere stay where they are.`
        : t`The project moves to a new folder, with the slices, imported audio and builds Audiodiver made for it. Files you picked from elsewhere stay where they are.`,
      ok: t`Move`, cancel: t`Keep It Here`,
    });
    if (ok) await actions.moveToOwnFolder();
  };
  const others = p.folder_projects, elsewhere = p.files_elsewhere;
  return (
    <section className="set-sec">
      <h2><Trans>Folder</Trans> <Help tip={t`Where the project file and the files it uses are kept`} page="project-folders#the-project-folder" /></h2>
      <p className="path" data-tip={p.path} data-tip-clip>{p.folder}</p>
      <div className="row-btns">
        <button className="btn quiet" onClick={() => reveal(p.path)}><Trans>Show in Folder</Trans></button>
        <button className="btn quiet" onClick={moveTo} disabled={busy} data-tip={t`Move the project to another folder`}
          data-tip-more={t`The project still finds every file it uses`}><Trans>Move Project</Trans></button>
      </div>
      {!p.own_folder && (
        <div className="warn-box">
          <p>{others
            ? plural(others, { one: "Another project is in this folder and uses the same slices and imported folders.", other: "# other projects are in this folder and use the same slices and imported folders." })
            : t`This project is in a shared place, such as the Desktop or Documents.`}
            {" "}<Help tip={t`Audiodiver puts the slices, the imported audio and the builds beside the project file. In a folder that holds only this project, they stay apart from other files.`} page="project-folders#moving-a-project-into-a-new-folder" /></p>
          <div className="row-btns">
            <button className="btn" onClick={move} disabled={busy}><Trans>Move to a New Folder</Trans></button>
          </div>
        </div>
      )}
      {p.files_elsewhere > 0 && (
        <div className="info-box">
          <p>{plural(elsewhere, { one: "# file the project uses is outside the project folder.", other: "# files the project uses are outside the project folder." })}
            {" "}<Help tip={t`Copies them into the project folder, so the project can be moved or copied as one folder`} page="project-folders#collecting-files" /></p>
          <div className="row-btns">
            <button className="btn" onClick={actions.collectFiles} disabled={busy}><Trans>Collect Files</Trans></button>
          </div>
        </div>
      )}
    </section>
  );
}

type Unused = { folder: string; files: { path: string; rel: string; bytes: number }[]; bytes: number };

/** The files in Audiodiver's folders beside the project that nothing uses: found on request, removed to the Recycle
    Bin. The list is taken again when the project changes. */
function UnusedFiles({ busy: working }: { busy: boolean }) {
  const { project, run, quick } = useEditor();
  const [found, setFound] = useState<Unused | null>(null);
  const [busy, setBusy] = useState(false);
  const revision = project?.revision;
  useEffect(() => { setFound(null); }, [revision]);
  const find = async () => {
    setBusy(true);
    const r = await run<Unused>("unused_files");
    setBusy(false);
    if (r) setFound(r);
  };
  const remove = async () => {
    if (!found?.files.length) return;
    const n = found.files.length;
    const ok = await confirm({
      title: plural(n, { one: "Remove # unused file?", other: "Remove # unused files?" }),
      text: plural(n, { one: "It goes to the Recycle Bin.", other: "They go to the Recycle Bin." }),
      ok: t`Remove`, cancel: t({ message: "Keep", comment: "Answer to the question whether to remove the unused files: keeps them" }),
    });
    if (!ok) return;
    const r = await run<{ removed: number; left: number; bytes: number }>("unused_remove", { paths: found.files.map((f) => f.path) });
    if (!r) return;
    setFound(null);
    const removed = r.removed, left = r.left;
    quick(removed ? (left ? t`${plural(removed, { one: "# file moved to the Recycle Bin", other: "# files moved to the Recycle Bin" })}, ${plural(left, { one: "# couldn't be removed", other: "# couldn't be removed" })}`
      : plural(removed, { one: "# file moved to the Recycle Bin", other: "# files moved to the Recycle Bin" }))
      : t`No files were removed`, removed ? "done" : "info");
  };
  // the counts the list names
  const count = found?.files.length ?? 0, size = found ? fmtBytes(found.bytes) : "", more = count - 8;
  return (
    <section className="set-sec">
      <h2><Trans>Unused files</Trans> <Help tip={t`Files Audiodiver made for the project that nothing uses any more`} page="project-folders#unused-files" /></h2>
      <div className="row-btns">
        <button className="btn" onClick={find} disabled={busy || working}>{busy ? t({ message: "Looking", comment: "The Find Unused Files button while it looks" }) : t`Find Unused Files`}</button>
        {!!found?.files.length && <button className="btn quiet" onClick={remove} disabled={working}><Trans>Remove</Trans></button>}
      </div>
      {found && (found.files.length ? (
        <>
          <p className="set-note">{t`${plural(count, { one: "# file is unused", other: "# files are unused" })} (${size}).`}</p>
          <ul className="unused-list">
            {found.files.slice(0, 8).map((f) => <li key={f.path}>{f.rel}</li>)}
            {found.files.length > 8 && <li>{plural(more, { one: "and # more", other: "and # more" })}</li>}
          </ul>
        </>
      ) : <p className="set-note"><Trans>No unused files.</Trans></p>)}
    </section>
  );
}

// ---------------------------------------------------------------- the icon

const SWATCHES: [string, string][] = [
  ["#ffd400", t`Super Earth yellow`], ["#ffffff", t`White`], ["#e6e6e6", t`Light grey`],
  ["#8a8f98", t({ message: "Steel", comment: "A colour for the icon border" })],
  ["#2b2f36", t({ message: "Gunmetal", comment: "A colour for the icon border" })],
  ["#181b20", t({ message: "Dark", comment: "A colour for the icon border" })], ["#000000", t`Black`], ["#d8312b", t`Automaton red`],
  ["#f28c28", t`Terminid orange`], ["#7d5cff", t`Illuminate violet`], ["#3fc1e8", t`Cyan`], ["#2f6db5", t`Democracy blue`],
];

/** The logo's colours: its own yellow first (the default icon as it comes), then the border's other swatches. */
const LOGO_SWATCHES: [string, string][] = [["#ffe800", t`Audiodiver yellow`], ...SWATCHES.slice(1)];

type IconProps = { icon: Icon; frame: IconFrame; setIcon: (i: Icon) => void; saveIcon: (i?: Icon) => void };

/** The icon: an image, or Audiodiver's default icon until one is chosen, with a frame (a border and rounded corners)
    either way. */
function IconEditor({ icon, frame, setIcon, saveIcon }: IconProps) {
  const { project, actions } = useEditor();
  const p = project!;
  const image = icon.image;
  const set = (patch: Icon) => saveIcon({ ...icon, ...patch });             // a click: saved at once
  const slide = (patch: Icon) => setIcon({ ...icon, ...patch });            // a slider moving: previewed, saved on release
  const toDefault = () => { const { image: _, ...rest } = icon; saveIcon(rest); };

  return (
    <section className="set-sec">
      <h2><Trans>Icon</Trans> <Help tip={t`Cropped to a centred square and resized to 540 × 540. Drop an image on the preview to use it.`} page="build-and-install#icon" /></h2>
      <div className="ico-body view-in" key={image ? "image" : "default"}>
        <p className="path" data-tip={image} data-tip-clip>{image ?? t`Default icon`}</p>
        <div className="row-btns">
          <button className="btn" onClick={() => actions.setIcon()}>{image ? t`Choose Another Image` : t`Choose an Image`}</button>
          {image && <button className="btn quiet" disabled={p.problem_kinds.includes("icon_missing")}
            onClick={() => reveal(fullPath(p.folder, image))}><Trans>Show in Folder</Trans></button>}
          {image && <button className="btn quiet" onClick={toDefault} data-tip={t`The image file stays where it is`}><Trans>Use Default Icon</Trans></button>}
        </div>
      </div>

      <div className="ico-grid ico-frame">
        {!image && <>
          <span className="ico-label"><Trans comment="The colour of the logo on the default icon">Icon colour</Trans></span>
          <div className="ico-cell">
            <ColorPick label={t`Icon colour`} value={frame.color} swatches={LOGO_SWATCHES} onChange={(c) => set({ color: c })} onTry={(c) => slide({ color: c })} />
          </div>
        </>}
        <label className="ico-label" htmlFor="ico-border"><Trans comment="The icon frame: the width of the border">Border size</Trans></label>
        <div className="ico-cell ico-slide">
          <input id="ico-border" type="range" style={rangeVars(frame.border, 0, 48)} min={0} max={48} step={1} value={frame.border}
            onChange={(e) => slide({ border: Number(e.target.value) })} onPointerUp={() => saveIcon()} onKeyUp={() => saveIcon()} />
          <span className="val">{frame.border ? `${frame.border} px` : t({ message: "None", comment: "The icon border: no border" })}</span>
        </div>
        <label className="ico-label" htmlFor="ico-radius"><Trans comment="The icon frame: how round the corners are">Border corner radius</Trans></label>
        <div className="ico-cell ico-slide">
          <input id="ico-radius" type="range" style={rangeVars(frame.radius, 0, 270)} min={0} max={270} step={2} value={frame.radius}
            onChange={(e) => slide({ radius: Number(e.target.value) })} onPointerUp={() => saveIcon()} onKeyUp={() => saveIcon()} />
          <span className="val">{frame.radius >= 270 ? t({ message: "Circle", comment: "The icon corners: round all the way" })
            : frame.radius ? `${frame.radius} px` : t({ message: "Square", comment: "The icon corners: not rounded" })}</span>
        </div>
        <span className="ico-label"><Trans>Border colour</Trans></span>
        <div className="ico-cell">
          <ColorPick label={t`Border colour`} value={frame.border_color} onChange={(c) => set({ border_color: c })} onTry={(c) => slide({ border_color: c })} disabled={!frame.border} />
        </div>
      </div>
    </section>
  );
}

/** A colour from the swatches, or any colour from the system's picker (tried while it is open, saved when it closes). */
function ColorPick({ label, value, onChange, onTry, disabled, swatches = SWATCHES }: {
  label: string; value: string; onChange: (c: string) => void; onTry: (c: string) => void; disabled?: boolean; swatches?: [string, string][];
}) {
  const custom = !swatches.some(([c]) => c === value);
  const input = useRef<HTMLInputElement>(null);
  const done = useRef(onChange);
  done.current = onChange;
  useEffect(() => { // React's onChange fires on every move in the picker; the native change event once, at the end
    const el = input.current;
    const commit = () => done.current(el!.value);
    el?.addEventListener("change", commit);
    return () => el?.removeEventListener("change", commit);
  }, []);
  return (
    <div className={`swatches${disabled ? " off" : ""}`} role="radiogroup" aria-label={label} aria-disabled={disabled}>
      {swatches.map(([c, name]) => (
        <button key={c} role="radio" aria-checked={value === c} aria-label={name} className={`swatch${value === c ? " on" : ""}`}
          style={{ ["--c" as any]: c }} data-tip={name} disabled={disabled} onClick={() => onChange(c)} />
      ))}
      <label className={`swatch any${custom ? " on" : ""}`} style={custom ? { ["--c" as any]: value } : undefined}
        data-tip={custom ? t({ message: `${value}: change it`, comment: "value is a colour code, such as #ff8800" }) : t`Any colour`}>
        {!custom && <span aria-hidden>+</span>}
        <input ref={input} type="color" value={value} disabled={disabled} aria-label={t`${label}: any colour`} onChange={(e) => onTry(e.target.value)} />
      </label>
    </div>
  );
}

/** The icon as a build would package it, redrawn shortly after a change. An image dropped on it becomes the icon.
    The Build tab shows it too, over the Build button. */
export function IconPreview({ preview, name, description }: { preview?: Icon; name: string; description: string }) {
  const { project } = useEditor();
  // sliding redraws the icon after a short pause, not on every step
  const key = preview ? JSON.stringify(preview) : "";
  const [shown, setShown] = useState(key);
  useEffect(() => {
    const t = setTimeout(() => setShown(key), 160);
    return () => clearTimeout(t);
  }, [key]);
  // asked for again only when the icon looks different (icon_sig), so the tab shows it at once when it comes back
  const src = iconUrl(project!.icon_sig, shown ? JSON.parse(shown) : undefined);
  const [failed, setFailed] = useState<string | null>(null);
  // the last icon drawn stays up while the next one loads, so a change never blanks it
  const [ready, setReady] = useState<string | null>(null);
  useEffect(() => {
    if (ready === src) return;
    let live = true;
    const img = new Image();
    img.onload = () => { if (live) setReady(src); };
    img.onerror = () => { if (live) setFailed(src); };
    img.src = src;
    return () => { live = false; };
  }, [src]); // eslint-disable-line react-hooks/exhaustive-deps
  const drawn = ready ?? src;
  return (
    <div className="pkg-preview" aria-label={t({ message: "Preview", comment: "The icon, name and description as the mod manager shows them" })}>
      <div className="pkg-icon" data-drop={JSON.stringify({ kind: "icon" })}>
        {failed === src ? <span className="pkg-icon-missing"><Trans>The image can't be read. Choose another, or use the default icon.</Trans></span>
          : <img src={drawn} alt={t`Mod icon`} width={540} height={540} />}
      </div>
      <div className="pkg-card">
        <b>{name}</b>
        {description && <span className="pkg-desc" data-tip={description.length > 160 ? description : undefined}>{description}</span>}
      </div>
      <p className="set-note"><Trans>File name</Trans> <b>{project!.zip_name}</b></p>
    </div>
  );
}
