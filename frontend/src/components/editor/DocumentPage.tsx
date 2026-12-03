/**
 * Página do editor de arquivo de texto (aba de documento, rota `/edit/<path>`).
 *
 * Carregada só por `import()` dinâmico (`lazy` em App.tsx): o CodeMirror e as linguagens
 * YAML/JSON entram num chunk próprio, baixado ao abrir o primeiro documento.
 * - Lê e escreve só pelo store do documento (`entry.document`, state/document.ts).
 * - Barra com "Save" (grava por cima; desabilitado em só leitura, salvando ou sem alteração) e
 *   "Cancel" (fecha a aba por `closeTab`, que já pede confirmação com alteração pendente).
 * - ⌘S/Ctrl+S salva enquanto a aba está montada (só a aba ativa monta) e a janela Settings está fechada,
 *   como no notebook.
 * - Só leitura (não UTF-8 ou acima de 2 MiB): aviso, editor não editável e Save desabilitado.
 * - Rename do arquivo: a página segue montada (chave = aba + extensão, em App.tsx) e lê o caminho
 *   do store; o editor só remonta quando a extensão (e com ela a linguagem) muda.
 * - Highlight e tema são os das células (`notebookEditorTheme`, `--sx-code-*`); fonte de código
 *   ou da interface conforme o tipo de arquivo (`--doc-font` em DocumentPage.module.css).
 */
import { closeBrackets, closeBracketsKeymap } from "@codemirror/autocomplete";
import { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { json } from "@codemirror/lang-json";
import { SQLDialect, sql } from "@codemirror/lang-sql";
import { yaml } from "@codemirror/lang-yaml";
import { bracketMatching, HighlightStyle, indentOnInput, indentUnit, syntaxHighlighting } from "@codemirror/language";
import { Compartment, EditorState, type Extension, Prec, type Text } from "@codemirror/state";
import { drawSelection, EditorView, keymap, lineNumbers } from "@codemirror/view";
import { tags as t } from "@lezer/highlight";
import { useEffect, useRef } from "react";
import { useStore } from "zustand";
import { basename } from "../../lib/paths";
import { isSettingsOpen } from "../../state/router";
import type { DocumentEntry } from "../../state/workspace";
import { useWorkspace } from "../../state/workspace";
import {
  notebookEditorTheme,
  pythonNotebookLanguage,
  pythonRoleHighlight,
  sqlRoleHighlight,
} from "../notebook/editorTheme";
import styles from "./DocumentPage.module.css";

type DocLanguage = "python" | "sql" | "yaml" | "json" | "text";

/**
 * Linguagem pela extensão, entre as que abrem como documento: `.py`/`.sql` com a mesma linguagem e
 * papéis das células, `.yaml`/`.yml` e `.json` com lang-yaml/lang-json, o resto (`.txt`) sem linguagem.
 */
function languageOf(path: string): DocLanguage {
  const name = basename(path).toLowerCase();
  if (name.endsWith(".py")) return "python";
  if (name.endsWith(".sql")) return "sql";
  if (name.endsWith(".yaml") || name.endsWith(".yml")) return "yaml";
  if (name.endsWith(".json")) return "json";
  return "text";
}

// Mesmo dialeto das células SQL (CodeEditor.tsx): Spark SQL aceita crase como aspas de identificador.
const sparkSqlDialect = SQLDialect.define({ identifierQuotes: '`"' });

/**
 * Chave de YAML/JSON (`definition(propertyName)` / `propertyName`) na cor de função da paleta das
 * células; sem esta regra cairia no texto neutro de variável. Só entra nessas duas linguagens
 * (em Python, `propertyName` é atributo e deve continuar neutro).
 */
const dataKeyHighlight = Prec.high(
  syntaxHighlighting(HighlightStyle.define([{ tag: [t.propertyName, t.definition(t.propertyName)], color: "var(--syntax-function)" }])),
);

function languageExtension(language: DocLanguage): Extension {
  switch (language) {
    case "python":
      return [pythonNotebookLanguage(), indentUnit.of("    "), pythonRoleHighlight];
    case "sql":
      return [sql({ dialect: sparkSqlDialect }), indentUnit.of("  "), sqlRoleHighlight];
    case "yaml":
      return [yaml(), indentUnit.of("  "), dataKeyHighlight];
    case "json":
      return [json(), indentUnit.of("  "), dataKeyHighlight];
    case "text":
      return EditorView.lineWrapping;
  }
}

/**
 * Ajustes do tema das células para um arquivo inteiro: ocupa a altura da página, fonte por
 * `--doc-font` e gutter de números de linha com linha de 1px. O prefixo `&.cm-editor` sobe a
 * especificidade acima das regras claro/escuro do tema base (`&light .cm-gutters`).
 */
const documentTheme = Prec.high(
  EditorView.theme({
    "&": { height: "100%" },
    ".cm-scroller": { fontFamily: "var(--doc-font)" },
    ".cm-content": { fontFamily: "var(--doc-font)", padding: "var(--space-3) 0 var(--space-16)" },
    ".cm-line": { padding: "0 var(--space-4)" },
    "&.cm-editor .cm-gutters": {
      backgroundColor: "var(--color-bg)",
      color: "var(--color-text-subtle)",
      borderRight: "1px solid var(--color-border)",
    },
    "&.cm-editor .cm-lineNumbers .cm-gutterElement": { padding: "0 var(--space-2) 0 var(--space-3)" },
  }),
);

/**
 * `\r\n` quando é a única quebra do arquivo. Sem isso o CodeMirror normaliza para `\n`: o Save
 * trocaria as quebras do arquivo inteiro e desfazer tudo nunca voltaria a "sem alteração". Arquivo
 * com quebras misturadas fica no padrão (o separador do CodeMirror é um só). Com o separador fixo,
 * só ele quebra linha: texto colado ou arrastado tem as quebras convertidas para não deixar `\n`
 * solto dentro de uma linha.
 */
function lineSeparatorOf(text: string): Extension {
  if (!text.includes("\r\n") || /(?<!\r)\n/.test(text)) return [];
  return [
    EditorState.lineSeparator.of("\r\n"),
    EditorView.clipboardInputFilter.of((input) => input.replace(/\r\n?|\n/g, "\r\n")),
  ];
}

function contentLabel(name: string): Extension {
  return EditorView.contentAttributes.of({ "aria-label": `Contents of ${name}` });
}

const READONLY_NOTICE =
  "Read-only: this file is not valid UTF-8 or is larger than 2 MiB, so it opens without editing. Save is disabled.";

export function DocumentPage({ entry }: { entry: DocumentEntry }) {
  const store = entry.document;
  const status = useStore(store, (s) => s.status);
  const loadError = useStore(store, (s) => s.loadError);
  const loadErrorStatus = useStore(store, (s) => s.loadErrorStatus);
  const readonly = useStore(store, (s) => s.readonly);
  const dirty = useStore(store, (s) => s.dirty);
  const saving = useStore(store, (s) => s.saving);
  const saveError = useStore(store, (s) => s.saveError);
  const lastSavedAt = useStore(store, (s) => s.lastSavedAt);
  // Do store, não de `entry.path`: o rename troca o caminho sem remontar a página.
  const path = useStore(store, (s) => s.path);

  const language = languageOf(path);
  const name = basename(path);
  const canSave = status === "ready" && !readonly && !saving && dirty;

  // ⌘S/Ctrl+S: salva (inclusive com o foco no editor) e nunca abre o "salvar página" do navegador. Com a janela
  // Settings aberta por cima, não age e o evento segue intacto: lá, ⌘S aplica a Appearance.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (isSettingsOpen()) return;
      const mod = e.metaKey || e.ctrlKey;
      if (!mod || e.altKey || e.shiftKey || e.key.toLowerCase() !== "s") return;
      e.preventDefault();
      if (e.repeat) return;
      const s = store.getState();
      if (s.status === "ready" && !s.readonly && s.dirty) void s.save();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [store]);

  let state = "";
  if (status === "ready") {
    if (saving) state = "Saving…";
    else if (dirty) state = "Unsaved changes";
    else if (lastSavedAt !== null) state = "Saved";
  }

  let body;
  if (status === "ready") {
    body = <DocumentEditor entry={entry} language={language} readonly={readonly} name={name} />;
  } else if (status === "error") {
    const reason = loadErrorStatus === 404 ? "The file was not found." : (loadError ?? "Could not open the file.");
    // Recarregar só a partir do erro: em `ready` descartaria a edição em curso.
    body = (
      <div className={styles.message}>
        <p className={styles.messageError} role="alert">
          {reason}
        </p>
        <p className={styles.errorActions}>
          <button type="button" className="btn" onClick={() => useWorkspace.getState().reload(entry.path)}>
            Try again
          </button>
          <button type="button" className="btn btn-ghost" onClick={() => useWorkspace.getState().closeTab(entry.path)}>
            Close tab
          </button>
        </p>
      </div>
    );
  } else {
    body = (
      <p className={styles.message} role="status">
        Opening file…
      </p>
    );
  }

  // Código usa a fonte de código do Appearance; `.txt` é prosa e usa a fonte da interface.
  return (
    <div className={styles.page} data-font={language === "text" ? "ui" : "code"} data-testid="document-page">
      <div className={styles.bar}>
        <span className={styles.name} title={path}>
          {name}
        </span>
        <span className={styles.state} aria-live="polite">
          {state}
        </span>
        <div className={styles.buttons}>
          <button type="button" className="btn" onClick={() => useWorkspace.getState().closeTab(entry.path)}>
            Cancel
          </button>
          <button type="button" className="btn btn-primary" disabled={!canSave} onClick={() => void store.getState().save()}>
            Save
          </button>
        </div>
      </div>
      {status === "ready" && readonly ? (
        <p className={`${styles.notice} ${styles.noticeReadonly}`} role="note" data-testid="document-readonly">
          {READONLY_NOTICE}
        </p>
      ) : null}
      {saveError ? (
        <p className={`${styles.notice} ${styles.noticeError}`} role="alert">
          {saveError}
        </p>
      ) : null}
      <div className={styles.body}>{body}</div>
    </div>
  );
}

/**
 * CodeMirror do documento. Monta com o documento já carregado (`status === "ready"`); um novo
 * `load()` passa por "loading" e remonta, então o conteúdo só precisa ser lido na criação.
 * Enquanto montado é o dono do texto em edição (`bindEditor`). A rolagem fica em
 * `entry.view.scrollTop` entre trocas de aba. O nome só entra no rótulo acessível, trocado no
 * lugar quando o arquivo é renomeado: recriar o editor por causa dele perderia o desfazer.
 */
function DocumentEditor({
  entry,
  language,
  readonly,
  name,
}: {
  entry: DocumentEntry;
  language: DocLanguage;
  readonly: boolean;
  name: string;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  const nameRef = useRef(name);
  const labelRef = useRef(new Compartment());

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const store = entry.document;
    const { content, original } = store.getState();
    // `dirty` compara a árvore de texto com a do disco (`Text.eq`), sem gerar a string a cada tecla;
    // partindo do próprio documento inicial, a comparação pula os trechos que não mudaram.
    let lastRead: { doc: Text; text: string } | null = null;
    // Atribuído logo após criar o estado: depende dele para quebrar o texto do disco em linhas.
    let savedDoc: Text;
    const state = EditorState.create({
      doc: content,
      extensions: [
        lineSeparatorOf(original),
        drawSelection({ drawRangeCursor: false }),
        history(),
        indentOnInput(),
        bracketMatching(),
        closeBrackets(),
        lineNumbers(),
        keymap.of([...closeBracketsKeymap, ...defaultKeymap, ...historyKeymap, indentWithTab]),
        languageExtension(language),
        notebookEditorTheme,
        documentTheme,
        readonly ? [EditorState.readOnly.of(true), EditorView.editable.of(false)] : [],
        labelRef.current.of(contentLabel(nameRef.current)),
        EditorView.updateListener.of((u) => {
          if (u.docChanged) store.getState().markEdited(!u.state.doc.eq(savedDoc));
        }),
      ],
    });
    savedDoc = content === original ? state.doc : state.toText(original);
    const view = new EditorView({ parent: host, state });
    viewRef.current = view;
    const unbind = store.getState().bindEditor({
      // `sliceDoc` junta as linhas com o separador do estado; o `Text` sozinho usaria sempre `\n`.
      read: () => {
        const doc = view.state.doc;
        const text = view.state.sliceDoc();
        lastRead = { doc, text };
        return text;
      },
      saved: (text) => {
        savedDoc = lastRead?.text === text ? lastRead.doc : view.state.toText(text);
        return !view.state.doc.eq(savedDoc);
      },
    });
    // Restaura depois do primeiro layout; só grava a rolagem de volta se ela chegou a ser restaurada.
    let restored = false;
    const frame = requestAnimationFrame(() => {
      view.scrollDOM.scrollTop = entry.view.scrollTop;
      restored = true;
      if (!readonly) view.focus();
    });
    return () => {
      cancelAnimationFrame(frame);
      if (restored) entry.view.scrollTop = view.scrollDOM.scrollTop;
      unbind();
      viewRef.current = null;
      view.destroy();
    };
  }, [entry, language, readonly]);

  useEffect(() => {
    if (nameRef.current === name) return;
    nameRef.current = name;
    viewRef.current?.dispatch({ effects: labelRef.current.reconfigure(contentLabel(name)) });
  }, [name]);

  return <div ref={hostRef} className={styles.editor} />;
}
