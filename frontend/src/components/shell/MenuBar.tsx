/**
 * Barra de menus File / Edit / View / Run / Settings / Help (+ About) do header. Os itens
 * são montados na abertura de cada menu a partir da aba ativa: `entry` (notebook) ou `doc`
 * (documento de texto). Sem notebook ativo, os itens que dependem dele ficam desabilitados;
 * na aba de documento, File › Save grava o documento e File › Close file fecha a aba
 * (com confirmação se houver alteração).
 */
import { exportNotebook, type ExportFormat } from "../../api/export";
import { saveBlob } from "../../lib/download";
import { basename, dirname } from "../../lib/paths";
import { useAppearance } from "../../state/appearance";
import { type EditableCellType, type InsertWhere, toNotebook } from "../../state/notebook";
import { openAppearance, openSettings } from "../../state/router";
import { type ThemePref, useTheme } from "../../state/theme";
import { getTargetDir } from "../../state/notebookTree";
import { createUntitledNotebook, type DocumentEntry, type NotebookEntry, useWorkspace } from "../../state/workspace";
import { kernelAlive, kernelHasWork, kernelReady } from "../kernel/KernelStatus";
import { Menu, type MenuItem } from "./Menu";
import styles from "./Banner.module.css";

const THEMES: { pref: ThemePref; label: string }[] = [
  { pref: "light", label: "Light theme" },
  { pref: "dark", label: "Dark theme" },
  { pref: "light-colorized", label: "Light Colorized theme" },
  { pref: "dark-colorized", label: "Dark Colorized theme" },
  { pref: "system", label: "System theme" },
];

export function newNotebook(entry: NotebookEntry | null): void {
  const dir = entry ? dirname(entry.path) : getTargetDir();
  createUntitledNotebook(dir).catch((err: unknown) =>
    window.alert(`Could not create the notebook: ${err instanceof Error ? err.message : String(err)}`),
  );
}

function exportAs(entry: NotebookEntry, format: ExportFormat): void {
  const doc = toNotebook(entry.notebook.getState());
  const { code, markdown } = useAppearance.getState().current;
  const fonts = format === "html" ? { code, markdown } : undefined;
  exportNotebook(format, doc, basename(entry.path), fonts)
    .then(({ blob, filename }) => saveBlob(blob, filename ?? `notebook.${format}`))
    .catch((err: unknown) =>
      window.alert(`Could not export the notebook: ${err instanceof Error ? err.message : String(err)}`),
    );
}

function insert(entry: NotebookEntry, where: InsertWhere, type: EditableCellType): void {
  const nb = entry.notebook.getState();
  const id = nb.insertCell(where, nb.activeId, type);
  nb.selectCell(id, "edit");
}

function fileItems(entry: NotebookEntry | null, doc: DocumentEntry | null): MenuItem[] {
  const nb = entry?.notebook.getState();
  const ds = doc?.document.getState();
  const ready = nb?.status === "ready";
  const canSave = nb ? nb.status === "ready" && !nb.saving : ds ? ds.status === "ready" && !ds.readonly && !ds.saving && ds.dirty : false;
  const tabPath = entry?.path ?? doc?.path ?? null;
  return [
    { label: "New notebook", onSelect: () => newNotebook(entry), testId: "menu-file-new" },
    {
      label: "Save",
      shortcut: "⌘S",
      disabled: !canSave,
      onSelect: () => void (entry ? entry.notebook.getState().save() : doc?.document.getState().save()),
      testId: "menu-file-save",
    },
    "separator",
    {
      label: "Export .ipynb",
      disabled: !ready,
      onSelect: () => entry && exportAs(entry, "ipynb"),
      testId: "menu-file-export-ipynb",
    },
    {
      label: "Export .py",
      disabled: !ready,
      onSelect: () => entry && exportAs(entry, "py"),
      testId: "menu-file-export-py",
    },
    {
      label: "Export .html",
      disabled: !ready,
      onSelect: () => entry && exportAs(entry, "html"),
      testId: "menu-file-export-html",
    },
    "separator",
    {
      label: doc ? "Close file" : "Close notebook",
      disabled: tabPath === null,
      onSelect: () => tabPath !== null && useWorkspace.getState().closeTab(tabPath),
    },
  ];
}

function editItems(entry: NotebookEntry | null): MenuItem[] {
  const nb = entry?.notebook.getState();
  const ready = nb?.status === "ready";
  const i = nb ? nb.cells.findIndex((c) => c.id === nb.activeId) : -1;
  const hasCell = ready && i >= 0;
  const id = nb?.activeId ?? null;
  return [
    { label: "Insert code cell above", shortcut: "A", disabled: !ready, onSelect: () => entry && insert(entry, "above", "code") },
    { label: "Insert code cell below", shortcut: "B", disabled: !ready, onSelect: () => entry && insert(entry, "below", "code") },
    { label: "Insert markdown below", disabled: !ready, onSelect: () => entry && insert(entry, "below", "markdown") },
    "separator",
    { label: "Move cell up", disabled: !hasCell || i === 0, onSelect: () => id && nb?.moveCell(id, -1) },
    {
      label: "Move cell down",
      disabled: !hasCell || i === (nb?.cells.length ?? 0) - 1,
      onSelect: () => id && nb?.moveCell(id, 1),
    },
    "separator",
    { label: "Delete cell", shortcut: "D D", danger: true, disabled: !hasCell, onSelect: () => id && nb?.deleteCell(id) },
  ];
}

function viewItems(): MenuItem[] {
  const { pref, setPref } = useTheme.getState();
  const themes = THEMES.map((t) => ({ label: t.label, checked: pref === t.pref, onSelect: () => setPref(t.pref), testId: `menu-view-${t.pref}` }));
  return [
    {
      label: "Left panel",
      shortcut: "⌘B",
      checked: useWorkspace.getState().leftOpen,
      onSelect: () => useWorkspace.getState().toggleLeft(),
      testId: "menu-view-left-panel",
    },
    {
      label: "Right panel",
      shortcut: "⌥⌘B",
      checked: useWorkspace.getState().rightOpen,
      onSelect: () => useWorkspace.getState().toggleRight(),
      testId: "menu-view-right-panel",
    },
    {
      label: "Focus mode",
      shortcut: "⌘.",
      checked: useWorkspace.getState().focusMode,
      onSelect: () => useWorkspace.getState().toggleFocusMode(),
      testId: "menu-view-focus",
    },
    "separator",
    ...themes,
  ];
}

function runItems(entry: NotebookEntry | null): MenuItem[] {
  const k = entry?.kernel.getState();
  const nb = entry?.notebook.getState();
  const alive = k ? kernelAlive(k) : false;
  const ready = k ? kernelReady(k) : false;
  const active = nb?.cells.find((c) => c.id === nb.activeId);
  const hasWork = k ? kernelHasWork(k) : false;
  return [
    {
      label: "Run cell",
      shortcut: "⇧↵",
      disabled: !alive || active?.cell_type !== "code",
      onSelect: () => active && entry?.kernel.getState().runCell(active.id),
    },
    { label: "Run all", disabled: !alive, onSelect: () => entry?.kernel.getState().runAll(), testId: "menu-run-all" },
    "separator",
    { label: "Interrupt", disabled: !alive || !hasWork, onSelect: () => entry?.kernel.getState().interrupt() },
    { label: "Restart kernel", disabled: !ready, onSelect: () => entry?.kernel.getState().restart() },
    { label: "Restart and run all", disabled: !ready, onSelect: () => entry?.kernel.getState().restartAndRunAll() },
  ];
}

function settingsItems(): MenuItem[] {
  return [
    { label: "Appearance…", shortcut: "⌘,", onSelect: openAppearance, testId: "menu-settings-appearance" },
    { label: "Runtimes…", onSelect: openSettings, testId: "menu-settings-spark" },
  ];
}

function helpItems(): MenuItem[] {
  return [{ label: "Keyboard shortcuts", onSelect: () => useWorkspace.getState().setShortcutsOpen(true), testId: "menu-help-shortcuts" }];
}

export function MenuBar({ entry, doc = null, id }: { entry: NotebookEntry | null; doc?: DocumentEntry | null; id?: string }) {
  return (
    <nav id={id} className={styles.menubar} aria-label="Menus">
      <Menu trigger="File" testId="menu-file" items={() => fileItems(entry, doc)} />
      <Menu trigger="Edit" testId="menu-edit" items={() => editItems(entry)} />
      <Menu trigger="View" testId="menu-view" items={viewItems} />
      <Menu trigger="Run" testId="menu-run" items={() => runItems(entry)} />
      <Menu trigger="Settings" testId="menu-settings" items={settingsItems} />
      <Menu trigger="Help" testId="menu-help" items={helpItems} />
      <button
        type="button"
        className={styles.menuButton}
        data-testid="menu-about"
        aria-label="About Notisbook"
        onClick={() => useWorkspace.getState().setAboutOpen(true)}
      >About</button>
    </nav>
  );
}
