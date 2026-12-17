import { useEffect, useMemo, useState, type ReactNode } from "react";
import { t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { call, gameState, projectIconUrl } from "./api";
import { DISCORD_URL, HOME_ART, HOME_ART_HD1, KOFI_URL, REPO_URL, TICKER_URL } from "./content";
import { CloseIcon, DiscordIcon, LoadingIcon, FolderIcon, GithubIcon, ImportIcon, KofiIcon, MergeIcon, NextIcon, PrevIcon, ProjectIcon, ToolsIcon } from "./Icons";
import { nav, useNav, type Mode } from "./nav";
import { DitheredShade } from "./HomeVeil";
import { LINUX, openUrl } from "./platform";
import emblemHd1 from "./art/emblems/hd1.webp";
import emblemHd2 from "./art/emblems/hd2.webp";
import { useSettings } from "./settings";
import { useEditor } from "./store";
import { DEFAULT_SIZE, motionOn, useTheme, useThemeValue } from "./theme";

/** Where the app starts, laid out like the game's menu: a project to make, open (the last one opened) or import from
    a mod, and which one is loaded; below, Repatch and Combine. With no project open, the Project tab lists all the
    recent projects. Audiodiver Utils has no Home. */
export function Home() {
  const { project, actions, status, opening } = useEditor();
  const { homeTicker } = useSettings();
  const { mode } = useNav();
  const name = project?.name;
  // until the game of the mode is read, Home has the title and the game switch alone: no pictures, nothing to open
  const ready = gameState(status, mode).state === "ready";
  const art = !ready ? [] : mode === "hd1" ? HOME_ART_HD1 : HOME_ART;
  return (
    <section className={`home${art.length ? " with-art" : ""}${homeTicker ? "" : " no-ticker"}`} aria-label={t`Home`}>
      <div className="home-scroll">
        <div className="home-inner view-in">
          <header className="home-hero">
            <h1><Trans comment="The title on Home; <0/> is a line break">A new anthem<br />for Super Earth</Trans></h1>
          </header>
          <GamePick />
          {ready && <>

          {/* a menu, as the game's own: the yellow item is the way in; the Tools tab's two pages after a gap.
              Open Project holds the last project opened, after its words. It stays the same with a project open: a
              line under Open Project says which, with Go to Project and Close */}
          <nav className="home-menu" aria-label={t({ message: "Start", comment: "The menu on Home with New Project, Open Project and Import Mod" })}>
            <button className="menu-item hot" onClick={actions.newProject} data-tip={t`Start a mod`} data-tip-cmd="newProject">
              <span className="menu-label"><Trans>New Project</Trans></span><LevelMeter /></button>
            <div className={`menu-item menu-open${opening ? " opening" : ""}`}>
              <button className="menu-open-btn" onClick={() => actions.openProject()} data-tip={t`Open a .audi project or a .audipack pack`} data-tip-cmd="openProject"
                data-tip-more={t`A pack is a project and the files it uses, in one file`}><span className="menu-mark"><FolderIcon /></span><span className="menu-label"><Trans>Open Project</Trans></span></button>
              <Recent />
            </div>
            {mode === "hd2" && <button className="menu-item" onClick={() => actions.importMod()} data-tip={t`Make a project from an existing mod`}
              data-tip-more={t`A ZIP, .7z, .rar or .patch_0 file, with the audio, the sounds it adds and the text`}><MenuInner icon={<ImportIcon />}><Trans>Import Mod</Trans></MenuInner></button>}
            {project && (
              <div className="home-loaded">
                <span className="home-loaded-name"><Trans>Loaded: <b data-tip={project.path} data-tip-clip>{name}</b></Trans></span>
                <button className="btn quiet" onClick={() => nav.go("project")}><ProjectIcon /><Trans>Go to Project</Trans></button>
                <button className="btn quiet" onClick={actions.closeProject} data-tip={t`Close the project`} data-tip-cmd="closeProject"><CloseIcon /><Trans>Close</Trans></button>
              </div>
            )}
          </nav>

          {mode === "hd2" && <nav className="home-menu home-tools" aria-label={t`Tools`}>
            <button className="menu-item" onClick={() => nav.go("tools", "repatch")}
              data-tip={t`Rebuild an existing audio mod for the current game version, without a project`}
              data-tip-more={t`For a mod that went silent or wrong after a game update, or that mutes other sounds`}><MenuInner icon={<ToolsIcon />}><Trans>Repatch</Trans></MenuInner></button>
            <button className="menu-item" onClick={() => nav.go("tools", "combine")}
              data-tip={t`Make one mod out of several audio mods`}
              data-tip-more={t`For mods that change the same sound banks, where only the one deployed last plays`}><MenuInner icon={<MergeIcon />}><Trans>Combine Mods</Trans></MenuInner></button>
          </nav>}
          </>}

        </div>
      </div>
      {art.length ? <HomeArt key={mode} art={art} set={mode}><Community /></HomeArt>
        : <>{ready && <div className="home-art" aria-hidden><Meters /><Veil /></div>}<div className="home-corner"><Community /></div></>}
      {homeTicker && <Ticker />}
    </section>
  );
}

/** A menu button's inside: the icon on a square of its own, the words, and a chevron that comes forward on hover. */
function MenuInner({ icon, children }: { icon: ReactNode; children: ReactNode }) {
  return <><span className="menu-mark">{icon}</span><span className="menu-label">{children}</span><span className="menu-go" aria-hidden><NextIcon /></span></>;
}

const LEVELS = [38, 72, 100, 56, 86, 44, 68, 30]; // the bars of New Project's meter, as the logo's brow has them

/** At the end of New Project: a level meter, which plays while the pointer is on the button. */
function LevelMeter() {
  return <span className="menu-meter" aria-hidden>{LEVELS.map((h, i) => <i key={i} style={{ height: `${h}%`, ["--n" as any]: i }} />)}</span>;
}

const GAMES = [["hd1", "Helldivers 1"], ["hd2", "Helldivers 2"]] as const;
/** The skull of each game's logo, before its name on the switch. */
const EMBLEM: Record<Mode, string> = { hd1: emblemHd1, hd2: emblemHd2 };

/** Which game the window makes mods for, above the menu and as wide: a track whose thumb slides to the game in use. Both
    games are read at start-up, each on its own, and the window doesn't wait: a game being read is a button that
    can't be pressed yet, darker, with grey arrows going round, and one that wasn't found is struck through. The thumb
    comes once the game in use is read (the one used last; the other when that one isn't found). Under the track, a line says what is going on, with
    a way to choose a folder for a game that wasn't found. Each game has its own tabs and pictures, and a project is
    for one of them (nav.ts Mode); a project of the other game closes first. */
function GamePick() {
  const { project, actions, status } = useEditor();
  const { mode } = useNav();
  const states = { hd1: gameState(status, "hd1"), hd2: gameState(status, "hd2") };
  const at = states[mode].state === "ready" ? mode : "none";
  const pick = async (m: Mode) => {
    if (m === mode || states[m].state !== "ready") return;
    if (project && project.game !== m) await actions.closeProject();
    nav.setMode(m);
  };
  const [why, setWhy] = useState<string | null>(null); // why the folder just chosen can't be used
  const choose = (m: Mode) => (m === "hd1" ? actions.setHd1Folder() : actions.setGameFolder()).then((w) => setWhy(w));
  const scanning = GAMES.filter(([id]) => states[id].state === "scanning").map(([, n]) => n);
  const missing = GAMES.filter(([id]) => states[id].state === "missing");
  const line = scanning.length === 2 ? t`Scanning Helldivers 1 and Helldivers 2`
    : scanning.length ? t`Scanning ${scanning[0]}`
    : missing.length === 2 ? t`No game found`
    : missing.length ? t`${missing[0][1]} not found` : "";
  return (
    <div className="game-pick">
      <div className="game-switch" data-at={at} role="radiogroup" aria-label={t`Game`}>
        {GAMES.map(([id, name]) => {
          const st = states[id].state;
          return (
            <button key={id} role="radio" aria-checked={at === id} aria-disabled={st !== "ready"} data-state={st} onClick={() => pick(id)}
              data-tip={st === "scanning" ? t`Scanning ${name}` : st === "missing" ? t`${name} wasn't found`
                : id === "hd1" ? t`Make mods for Helldivers 1` : t`Make mods for Helldivers 2`}
              data-tip-more={st === "scanning" ? states[id].detail || undefined : st === "missing" ? states[id].detail || undefined
                : project && project.game !== id ? t`Closes the project open now` : undefined}>
              {st === "scanning" ? <span className="game-scan" aria-hidden><LoadingIcon /></span>
                : <img className={`game-emblem ${id}`} src={EMBLEM[id]} alt="" draggable={false} />}{name}</button>
          );
        })}
      </div>
      {line && (
        <p className="game-status" role="status" data-state={scanning.length ? "scanning" : "missing"}>
          <span>{line}</span>
          {!scanning.length && missing.map(([id, name]) => (
            <button key={id} className="link-text" onClick={() => choose(id)}
              data-tip={id === "hd1" ? t`Choose the Helldivers 1 install folder` : t`Choose the Helldivers 2 install folder`}>
              {missing.length === 2 ? t`Choose ${name} Folder` : t`Choose Folder`}</button>
          ))}
        </p>
      )}
      {why && !scanning.length && <p className="game-status game-why" data-state="missing">{why}</p>}
    </div>
  );
}

type Info = { path: string; exists: boolean; readable: boolean; name: string; game: Mode; modified: number | null };
const RECENT_ASKED = 8; // the last projects looked at, for one of the selected game that is still there

/** The last project opened for the game selected (not the loaded one), at the end of Open project: the mod's icon and
    name, and a click opens it. A project that is gone, can't be read or is for the other game gives way to the one
    before: opening it would switch the game without saying so. The Project tab lists them all. While a project opens
    (this one, or one chosen with Open project), the block is that project, with arrows going round in place of the
    icon. */
function Recent() {
  const { recent, project, actions, opening } = useEditor();
  const { mode } = useNav();
  const paths = recent.filter((p) => p !== project?.path).slice(0, RECENT_ASKED);
  const key = paths.join("\n");
  const [info, setInfo] = useState<Record<string, Info>>({});
  const [noIcon, setNoIcon] = useState("");
  useEffect(() => {
    if (!paths.length) return;
    let live = true;
    call<Info[]>("projects_info", { paths }).then((list) => { if (live) setInfo(Object.fromEntries(list.map((i) => [i.path, i]))); }).catch(() => {});
    return () => { live = false; };
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const p = opening ?? paths.find((x) => info[x]?.exists && info[x].readable && (info[x].game ?? "hd2") === mode);
  if (!p) return null;
  const name = info[p]?.name ?? p.split(/[\\/]/).pop()!.replace(/\.audi$/i, "");
  const busy = opening === p;
  return (
    <button className={`menu-recent${busy ? " opening" : ""}`} aria-busy={busy} aria-disabled={!!opening}
      onClick={() => actions.openProject(p)} data-tip={busy ? t`Opening ${name}` : t`Open ${name}`} data-tip-more={p}>
      {/* a project whose image is gone keeps the space, so the name doesn't move */}
      {busy ? <span className="menu-recent-icon menu-recent-wait" aria-hidden><LoadingIcon /></span>
        : noIcon === p || !info[p] ? <span className="menu-recent-icon" /> : (
          <img className="menu-recent-icon" src={projectIconUrl(p, String(info[p].modified ?? 0))} alt="" draggable={false} onError={() => setNoIcon(p)} />
        )}
      <span className="menu-recent-name">{name}</span>
    </button>
  );
}

/** The way to the modding community's Discord, for questions, feedback and help, to Ko-fi, for supporting
    Audiodiver, and to Audiodiver on GitHub, for the code, issues and releases (in the corner, over the art). */
function Community() {
  return (
    <div className="home-links">
      <button className="home-link" onClick={() => openUrl(DISCORD_URL)}
        data-tip={t({ message: "Helldivers 2 Modding on Discord", comment: "Helldivers 2 Modding is the name of the Discord server" })}
        data-tip-more={t`Questions, feedback and help. Opens discord.gg/helldiversmodding`} data-tip-side="top">
        <DiscordIcon />Discord</button>
      <button className="home-link" onClick={() => openUrl(KOFI_URL)} data-tip={t`Support Audiodiver on Ko-fi`}
        data-tip-more={t`Opens ko-fi.com/alomare`} data-tip-side="top">
        <KofiIcon />Ko-fi</button>
      <button className="home-link" onClick={() => openUrl(REPO_URL)} data-tip={t`Audiodiver on GitHub`}
        data-tip-more={t`The source code, issues and releases. Opens github.com/Alomare/Audiodiver`} data-tip-side="top">
        <GithubIcon />GitHub</button>
    </div>
  );
}

const TICKER_SCALE = 0.625; // the overlay is 56px tall at scale 1, for a stream; 35px here at the usual text size

/** Divershub's news ticker along the bottom: the war's orders and news, as streams show them. Only to look at
    (it takes no clicks); it follows the text size and fades in once it has loaded. */
function Ticker() {
  const size = useThemeValue((t) => t.size);
  const [ready, setReady] = useState(false);
  // its page loads once Home has been drawn and the window is idle: its scripts (about 1 s on a slow PC, at every
  // visit to Home) came before Home answered, and a visit cut short now skips them
  const [load, setLoad] = useState(false);
  useEffect(() => {
    const id = requestIdleCallback(() => setLoad(true), { timeout: 1500 });
    return () => cancelIdleCallback(id);
  }, []);
  const scale = +(TICKER_SCALE * size / DEFAULT_SIZE).toFixed(3);
  if (!load) return null;
  const shown = `home-ticker${ready ? " ready" : ""}`;
  const frame = (className: string | undefined, at: number) => (
    <iframe className={className} src={`${TICKER_URL}?scale=${at}`} title={t`Divershub news ticker`}
      aria-hidden tabIndex={-1} sandbox="allow-scripts allow-same-origin" referrerPolicy="no-referrer" onLoad={() => setReady(true)} />
  );
  return (
    <>
      {/* WebKit (Linux) lays the overlay out taller than its CSS zoom says, and the strip's lower half was cut off: there
          it comes at its own size and a box around it is scaled. Scaling the frame itself left the right end of its
          background undrawn. */}
      {LINUX
        ? <div className={shown} style={{ width: `${100 / scale}%`, height: "56px", transform: `scale(${scale})`, transformOrigin: "left bottom" }}>{frame("home-ticker-frame", 1)}</div>
        : frame(shown, scale)}
      {/* the frame takes no pointer, so the tooltip that says what the strip is sits over it */}
      {ready && <div className="home-ticker-tip" aria-hidden data-tip={t`News and orders from the war`} />}
    </>
  );
}

const ART_SECONDS = 20;               // how long a picture stays before the next one comes
const ART_KEY = "audiodiver.homeArt"; // the picture Home starts on, so each launch opens on the next one

/** The picture a set opens on this time: the one after last time's. */
function firstPicture(set: Mode, count: number) {
  const key = set === "hd1" ? `${ART_KEY}.hd1` : ART_KEY;
  let at = 0;
  try {
    at = (Number(localStorage.getItem(key) ?? -1) + 1) % count || 0;
    localStorage.setItem(key, String(at));
  } catch { /* storage off: start on the first */ }
  return at;
}
const opening: Partial<Record<Mode, number>> = {}; // chosen once per launch; coming back to Home carries on from there

/** Over the art, under the page: a shade of the theme's background, at its strongest at the top left, gone by the
    bottom right. On Linux it is drawn dithered (HomeVeil.tsx), as WebKit bands the gradient. */
function Veil() {
  return LINUX ? <DitheredShade /> : <div className="home-shade" />;
}

/** The art behind Home: a game's pictures, one after the other. Each fills the tab (cropped to its shape,
    never stretched), drifts in very slowly (a 2% zoom over its time on screen) and gives way to the next with a
    cross-fade. With animations off (Settings ▸ Theme, or the system's own setting) one picture stays still, and
    the next launch shows the next one. The corner holds whatever Home puts there, on the left, and the picture
    controls (with more than one picture) on the right. */
function HomeArt({ art, set, children }: { art: string[]; set: Mode; children?: ReactNode }) {
  const moving = motionOn(useTheme()) && art.length > 1;
  // the picture that shows and, while it fades in, the one under it. A new key replays the fade and the zoom.
  const [layers, setLayers] = useState(() => [{ key: 0, at: (opening[set] ??= firstPicture(set, art.length)) }]);
  const top = layers[layers.length - 1];
  useEffect(() => { opening[set] = top.at; }, [set, top.at]);

  // a window that was hidden when a picture was due carries on when it shows again
  const [woken, wake] = useState(0);
  useEffect(() => {
    const seen = () => { if (!document.hidden) wake((n) => n + 1); };
    document.addEventListener("visibilitychange", seen);
    return () => document.removeEventListener("visibilitychange", seen);
  }, []);

  /** Straight to the picture before or after this one (the buttons in the corner); its full time starts again. */
  const step = (by: number) => setLayers((ls) => {
    const cur = ls[ls.length - 1];
    const next = { key: cur.key + 1, at: (cur.at + by + art.length) % art.length };
    return moving ? [cur, next] : [next];
  });

  useEffect(() => {
    if (!moving) return;
    const ready = new Image(); // read ahead, so the cross-fade never starts on a picture still loading
    ready.src = art[(top.at + 1) % art.length];
    const id = setTimeout(() => {
      if (document.hidden) return; // nobody is looking
      const show = () => setLayers((ls) => {
        const cur = ls[ls.length - 1];
        return [cur, { key: cur.key + 1, at: (cur.at + 1) % art.length }];
      });
      ready.decode().then(show, show);
    }, ART_SECONDS * 1000);
    return () => clearTimeout(id);
  }, [moving, top.key, top.at, woken, art]);

  return (
    <>
      <div className="home-art" aria-hidden style={{ ["--art-time" as any]: `${ART_SECONDS}s` }}>
        {(moving ? layers : [top]).map((l) => <img key={l.key} className="home-art-img" src={art[l.at]} alt="" draggable={false} />)}
        <Veil />
      </div>
      <div className="home-corner">
        {children}
        {art.length > 1 && (
          <div className="home-steps">
            <button onClick={() => step(-1)} aria-label={t`Previous picture`} data-tip={t`Previous picture`} data-tip-side="top"><PrevIcon /></button>
            {/* how long until the next picture: refills with each one, and isn't there while pictures stay still */}
            {moving && <span key={top.key} className="art-time" style={{ ["--art-time" as any]: `${ART_SECONDS}s` }} aria-hidden><i /></span>}
            <button onClick={() => step(1)} aria-label={t`Next picture`} data-tip={t`Next picture`} data-tip-side="top"><NextIcon /></button>
          </div>
        )}
      </div>
    </>
  );
}

/** The backdrop until there is art: a wall of level meters, like the bars on the logo's brow. */
function Meters() {
  const bars = useMemo(() => Array.from({ length: 72 }, (_, i) => {
    const level = 0.12 + 0.88 * Math.abs(Math.sin(i * 0.37) * Math.cos(i * 0.113 + 1.3)) ** 0.8;
    return { level, hot: i % 23 === 11 };
  }), []);
  return (
    <svg className="home-meters" viewBox="0 0 1440 400" preserveAspectRatio="none">
      {bars.map((b, i) => (
        <rect key={i} className={b.hot ? "hot" : undefined} x={i * 20 + 4} width={12} y={200 - b.level * 190} height={b.level * 380} />
      ))}
    </svg>
  );
}
