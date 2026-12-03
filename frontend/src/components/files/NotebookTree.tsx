/**
 * Árvore do cartão FILES (ARIA "tree" plana: `aria-level` em vez de grupos aninhados).
 * Mostra pastas, notebooks e os demais arquivos; clicar em pasta expande/recolhe, em notebook abre a
 * aba de notebook, em arquivo de texto editável (`isTextFilePath`: .txt .sql .yaml .yml .json .py) abre
 * a aba do editor e nos demais (ex.: `.csv`) só seleciona. O ícone de arquivo comum vem do mapeamento
 * único `fileFormatIcon` (genérico quando o formato não tem ícone); a extensão aparece uma vez só, no
 * próprio nome.
 * Menu de contexto: em pasta e na área vazia, New folder / New file… / New notebook; só em pasta (nunca em
 * arquivo nem na área vazia), SDP deploy; em qualquer item, Rename / Delete. Foco por roving tabindex. Rename e rascunhos de nova pasta/arquivo usam `NameInput` inline.
 */
import { type KeyboardEvent, type MouseEvent, useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import { type ContentEntry, isTextFilePath, NEW_FILE_HINT } from "../../api";
import { uniqueName } from "../../lib/paths";
import { type DirState, useNotebookTree } from "../../state/notebookTree";
import { activeTabPath, openDocument, openNotebook, useRouter } from "../../state/router";
import { useWorkspace } from "../../state/workspace";
import { extension } from "../data/fileExtension";
import { fileFormatIcon } from "../data/fileFormatIcon";
import { ContextMenu } from "../shell/ContextMenu";
import type { MenuItem } from "../shell/Menu";
import { ChevronRightIcon, FileIcon, FolderIcon, NotebookIcon } from "../shell/icons";
import styles from "./FileBrowser.module.css";
import treeStyles from "./NotebookTree.module.css";
import { formatAbsolute, formatRelative, formatSize } from "./format";
import { NameInput } from "./NameInput";

/** O que o rascunho de criação inline cria: pasta ou arquivo ("New file…"). */
export type CreateEntryKind = "folder" | "file";

export type Draft = { kind: "create"; dir: string; entry: CreateEntryKind } | { kind: "rename"; path: string } | null;

export interface NotebookTreeProps {
  draft: Draft;
  onCreate: (dir: string, entry: CreateEntryKind, name: string) => Promise<void>;
  /** Abre o rascunho de criação inline em `dir` (menu de contexto: New folder / New file…). */
  onStartCreate: (dir: string, entry: CreateEntryKind) => void;
  /** Cria "Untitled N.ipynb" em `dir` e abre a aba (menu de contexto: New notebook). */
  onNewNotebook: (dir: string) => void;
  onRename: (entry: ContentEntry, name: string) => Promise<void>;
  onCancelDraft: () => void;
  onStartRename: (entry: ContentEntry) => void;
  onDelete: (entry: ContentEntry) => void;
  /** Publica o projeto SDP da pasta (menu de contexto de pasta: SDP deploy). Sem ele, o item não aparece. */
  onSdpDeploy?: (entry: ContentEntry) => void;
  /** Deploy SDP em andamento: o item fica desabilitado até terminar. */
  sdpDeployBusy?: boolean;
  /** Chamado após o commit em que o texto das linhas pode ter mudado de largura. */
  onContentChange?: () => void;
}

type Row =
  | { kind: "entry"; key: string; entry: ContentEntry; level: number; dir: string }
  | { kind: "draft"; key: string; level: number; dir: string; entry: CreateEntryKind }
  | { kind: "status"; key: string; level: number; text: string };

/** Menu de contexto de um item (`entry`) ou da área vazia da árvore (`entry: null`, pasta raiz). */
type RowMenu = { x: number; y: number; entry: ContentEntry | null; origin: HTMLElement | null };

const INDENT_PX = 14;
const BASE_PAD_PX = 8;

function describe(entry: ContentEntry): string {
  const parts = [entry.name, `Modified: ${formatAbsolute(entry.mtime)} (${formatRelative(entry.mtime)})`];
  if (entry.type !== "dir") parts.push(`Size: ${formatSize(entry.size)}`);
  return parts.join("\n");
}

function EntryIcon({ entry }: { entry: ContentEntry }) {
  if (entry.type === "dir") return <FolderIcon size={14} className={styles.iconDir} />;
  if (entry.type === "notebook") return <NotebookIcon size={14} className={styles.iconNotebook} />;
  return (
    <span className={`${styles.iconFile} ${treeStyles.fileIcon}`} aria-hidden="true">
      {fileFormatIcon(extension(entry.name)) ?? <FileIcon size={14} />}
    </span>
  );
}

function buildRows(
  dir: string,
  level: number,
  dirs: Record<string, DirState>,
  expanded: Record<string, true>,
  draft: Draft,
  out: Row[],
): void {
  const state = dirs[dir];
  if (draft?.kind === "create" && draft.dir === dir) out.push({ kind: "draft", key: `draft:${dir}`, level, dir, entry: draft.entry });
  if (!state) return;
  const visible = state.entries;
  for (const entry of visible) {
    out.push({ kind: "entry", key: entry.path, entry, level, dir });
    if (entry.type === "dir" && expanded[entry.path]) buildRows(entry.path, level + 1, dirs, expanded, draft, out);
  }
  if (state.status === "loading" && state.entries.length === 0) {
    out.push({ kind: "status", key: `loading:${dir}`, level, text: "Loading…" });
  } else if (state.status === "error" && dir !== "") {
    out.push({ kind: "status", key: `error:${dir}`, level, text: `Could not list: ${state.error ?? "error"}` });
  } else if (state.status === "ready" && visible.length === 0 && dir !== "" && !(draft?.kind === "create" && draft.dir === dir)) {
    out.push({ kind: "status", key: `empty:${dir}`, level, text: "Empty" });
  }
}

export function NotebookTree({
  draft,
  onCreate,
  onStartCreate,
  onNewNotebook,
  onRename,
  onCancelDraft,
  onStartRename,
  onDelete,
  onSdpDeploy,
  sdpDeployBusy = false,
  onContentChange,
}: NotebookTreeProps) {
  const dirs = useNotebookTree((s) => s.dirs);
  const expanded = useNotebookTree((s) => s.expanded);
  const selected = useNotebookTree((s) => s.selected);
  const { toggle, expand, collapse, select } = useNotebookTree.getState();
  const tabs = useWorkspace((s) => s.tabs);
  const root = useWorkspace((s) => s.root);
  const activePath = useRouter((s) => activeTabPath(s.route));
  const openSet = useMemo(() => new Set(tabs), [tabs]);
  const [focusKey, setFocusKey] = useState<string | null>(null);
  const [menu, setMenu] = useState<RowMenu | null>(null);
  const refs = useRef(new Map<string, HTMLDivElement>());
  const closeMenu = useCallback(() => setMenu(null), []);

  const rows: Row[] = [];
  buildRows("", 1, dirs, expanded, draft, rows);
  const nav = rows.filter((r): r is Extract<Row, { kind: "entry" }> => r.kind === "entry");
  const activeKey = nav.some((r) => r.key === focusKey) ? focusKey : (nav[0]?.key ?? null);
  const rootEmpty = dirs[""]?.status === "ready" && rows.length === 0;

  // Avisa o dono da medição (FileBrowser) quando algo que altera a largura do texto muda: além de chave/nome,
  // linhas abertas e a ativa ganham peso de fonte maior (ver `.row[data-open|data-active]`).
  const measureKey = nav
    .map((r) => `${r.key}:${r.entry.name}:${openSet.has(r.entry.path) ? 1 : 0}:${r.entry.path === activePath ? 1 : 0}`)
    .join("\n");
  useLayoutEffect(() => {
    onContentChange?.();
  }, [measureKey, onContentChange]);

  const focusRow = (key: string | undefined) => {
    if (key) refs.current.get(key)?.focus();
  };

  function activate(entry: ContentEntry) {
    select({ path: entry.path, type: entry.type });
    if (entry.type === "dir") toggle(entry.path);
    else if (entry.type === "notebook") openNotebook(entry.path);
    else if (isTextFilePath(entry.path)) openDocument(entry.path);
    // Demais arquivos (ex.: .csv): só a seleção acima (não navega nem abre).
  }

  function openMenuAt(entry: ContentEntry, el: HTMLElement, x: number, y: number) {
    select({ path: entry.path, type: entry.type });
    setMenu({ x, y, entry, origin: el });
  }

  function onContextMenu(e: MouseEvent<HTMLDivElement>, entry: ContentEntry) {
    e.preventDefault();
    // Não sobe até a árvore (que abriria o menu da área vazia por cima deste).
    e.stopPropagation();
    // Tecla ContextMenu em alguns navegadores gera o evento sem coordenadas.
    if (e.clientX === 0 && e.clientY === 0) {
      const r = e.currentTarget.getBoundingClientRect();
      openMenuAt(entry, e.currentTarget, r.left + INDENT_PX, r.bottom);
    } else {
      openMenuAt(entry, e.currentTarget, e.clientX, e.clientY);
    }
  }

  /** Botão direito fora das linhas (área vazia, aviso de pasta vazia): menu de criação na raiz. */
  function onTreeContextMenu(e: MouseEvent<HTMLDivElement>) {
    if (e.target instanceof Element && e.target.closest('[role="treeitem"], [data-editing]')) return;
    e.preventDefault();
    select(null);
    // A div `role=tree` não é focável: ao fechar, o foco volta à linha que é a parada de Tab da árvore.
    const origin = activeKey ? (refs.current.get(activeKey) ?? null) : null;
    setMenu({ x: e.clientX, y: e.clientY, entry: null, origin });
  }

  function menuItems(target: RowMenu): MenuItem[] {
    const { entry } = target;
    const items: MenuItem[] = [];
    if (entry === null || entry.type === "dir") {
      const dir = entry?.path ?? "";
      items.push(
        { label: "New folder", onSelect: () => onStartCreate(dir, "folder") },
        { label: "New file…", onSelect: () => onStartCreate(dir, "file") },
        { label: "New notebook", onSelect: () => onNewNotebook(dir) },
      );
    }
    // O deploy publica um projeto SDP, que é sempre uma pasta: oferecê-lo em arquivo ou na área vazia não faria sentido.
    if (entry !== null && entry.type === "dir" && onSdpDeploy) {
      items.push("separator", {
        label: "SDP deploy",
        disabled: sdpDeployBusy,
        testId: "files-sdp-deploy",
        onSelect: () => onSdpDeploy(entry),
      });
    }
    if (entry !== null) {
      if (items.length > 0) items.push("separator");
      items.push(
        { label: "Rename", onSelect: () => onStartRename(entry) },
        { label: "Delete", danger: true, onSelect: () => onDelete(entry) },
      );
    }
    return items;
  }

  function openMenuAtRow(entry: ContentEntry) {
    const el = refs.current.get(entry.path);
    if (!el) return;
    const r = el.getBoundingClientRect();
    openMenuAt(entry, el, r.left + INDENT_PX, r.bottom);
  }

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>, row: Extract<Row, { kind: "entry" }>, index: number) {
    // Teclas digitadas no NameInput não são da árvore.
    if (e.target !== e.currentTarget) return;
    const { entry } = row;
    const isDir = entry.type === "dir";
    switch (e.key) {
      case "ArrowDown":
        focusRow(nav[index + 1]?.key);
        break;
      case "ArrowUp":
        focusRow(nav[index - 1]?.key);
        break;
      case "Home":
        focusRow(nav[0]?.key);
        break;
      case "End":
        focusRow(nav[nav.length - 1]?.key);
        break;
      case "ArrowRight":
        if (isDir) {
          if (!expanded[entry.path]) expand(entry.path);
          else {
            const next = nav[index + 1];
            if (next && next.level > row.level) focusRow(next.key);
          }
        }
        break;
      case "ArrowLeft":
        if (isDir && expanded[entry.path]) collapse(entry.path);
        else if (row.dir !== "") focusRow(row.dir);
        break;
      case "ContextMenu":
        openMenuAtRow(entry);
        break;
      case "F10":
        if (!e.shiftKey) return;
        openMenuAtRow(entry);
        break;
      case "Enter":
      case " ":
        activate(entry);
        break;
      default:
        return;
    }
    e.preventDefault();
  }

  function indent(level: number) {
    return { paddingLeft: `${BASE_PAD_PX + (level - 1) * INDENT_PX}px` };
  }

  return (
    <>
      <div
        className={styles.tree}
        // Ocupa a altura do cartão: o botão direito abaixo das linhas também abre o menu da área vazia.
        style={{ minHeight: "100%" }}
        role="tree"
        aria-label={`Files in ${root?.name ?? "root"}`}
        onClick={(e) => {
          if (e.target === e.currentTarget) select(null);
        }}
        onContextMenu={onTreeContextMenu}
      >
        {rows.map((row) => {
          if (row.kind === "status") {
            return (
              <div key={row.key} role="presentation" className={styles.treeStatus} style={indent(row.level + 1)}>
                {row.text}
              </div>
            );
          }
          if (row.kind === "draft") {
            const isFolder = row.entry === "folder";
            return (
              <div key={row.key} role="presentation" className={styles.row} data-editing="" style={indent(row.level)}>
                <span className={styles.chevron} aria-hidden="true" />
                {isFolder ? (
                  <FolderIcon size={14} className={styles.iconDir} />
                ) : (
                  <span className={`${styles.iconFile} ${treeStyles.fileIcon}`} aria-hidden="true">
                    <FileIcon size={14} />
                  </span>
                )}
                <NameInput
                  key={`create-${row.entry}`}
                  label={isFolder ? "New folder name" : `New file name (${NEW_FILE_HINT})`}
                  // Arquivo começa vazio: um nome-modelo com extensão levaria a "x.sql.txt" ao digitar só o stem.
                  initial={
                    isFolder
                      ? uniqueName(
                          (dirs[row.dir]?.entries ?? []).map((e) => e.name),
                          "New folder",
                          "",
                        )
                      : ""
                  }
                  allowUnchanged
                  onSubmit={(name) => onCreate(row.dir, row.entry, name)}
                  onCancel={onCancelDraft}
                />
              </div>
            );
          }
          const { entry } = row;
          const index = nav.findIndex((r) => r.key === row.key);
          const isDir = entry.type === "dir";
          const isOpen = isDir && Boolean(expanded[entry.path]);
          const renaming = draft?.kind === "rename" && draft.path === entry.path;
          const isSelected = selected?.path === entry.path;
          return (
            <div
              key={row.key}
              ref={(el) => {
                if (el) refs.current.set(row.key, el);
                else refs.current.delete(row.key);
              }}
              role="treeitem"
              aria-level={row.level}
              aria-expanded={isDir ? isOpen : undefined}
              aria-selected={isSelected}
              className={styles.row}
              style={indent(row.level)}
              tabIndex={row.key === activeKey ? 0 : -1}
              title={renaming ? undefined : describe(entry)}
              data-openable
              data-entry-type={entry.type}
              data-editing={renaming || undefined}
              data-open={openSet.has(entry.path) || undefined}
              data-active={entry.path === activePath || undefined}
              data-selected={isSelected || undefined}
              onFocus={() => setFocusKey(row.key)}
              onKeyDown={(e) => onKeyDown(e, row, index)}
              onContextMenu={renaming ? undefined : (e) => onContextMenu(e, entry)}
              onClick={renaming ? undefined : () => activate(entry)}
            >
              <span className={`${styles.chevron} ${isOpen ? styles.chevronOpen : ""}`} aria-hidden="true">
                {isDir ? <ChevronRightIcon size={12} /> : null}
              </span>
              <EntryIcon entry={entry} />
              {renaming ? (
                <NameInput
                  key={`rename-${entry.path}`}
                  label={`New name for ${entry.name}`}
                  initial={entry.name}
                  onSubmit={(name) => onRename(entry, name)}
                  onCancel={onCancelDraft}
                />
              ) : (
                <span className={styles.treeName}>{entry.name}</span>
              )}
            </div>
          );
        })}
        {rootEmpty && draft === null ? (
          <p className={styles.empty}>Empty folder. Right-click to create a folder, file or notebook.</p>
        ) : null}
      </div>
      {menu ? (
        <ContextMenu
          x={menu.x}
          y={menu.y}
          ariaLabel={menu.entry ? `Actions for ${menu.entry.name}` : `Actions for ${root?.name ?? "root"}`}
          items={menuItems(menu)}
          onClose={closeMenu}
          returnFocusTo={menu.origin}
        />
      ) : null}
    </>
  );
}
