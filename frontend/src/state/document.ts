/**
 * Store de UM documento de texto aberto (zustand vanilla, uma instância por aba de documento).
 * `createDocumentStore(path)` cria a instância; o registro das abas fica em `state/workspace.ts`
 * (`DocumentEntry`). A página do editor lê e escreve só por aqui.
 *
 * - `original`: conteúdo como está no disco (último GET ou último PUT bem-sucedido).
 * - Com o editor montado, o texto em edição vive nele (`bindEditor`) e só vira string no save
 *   e ao desmontar: remontar 2 MiB a cada tecla pesaria. `content` guarda o texto sem editor.
 * - `readonly` (do backend): não UTF-8 ou acima de 2 MiB → `save` recusa sem request.
 * - `save`: PUT grava por cima (última escrita vence). Edições feitas durante o PUT continuam
 *   `dirty` em relação ao que foi gravado.
 * - `load`: (re)carrega do disco descartando a edição em memória (confirmar é da UI).
 * - `setPath`: o arquivo (ou uma pasta acima) foi renomeado; o texto em edição continua e o próximo
 *   save grava no caminho novo. Durante o rename, `pauseSaves`/`resumeSaves` seguram o PUT.
 *
 * Este módulo não toca `window` nem o DOM.
 */
import { createStore, type StoreApi } from "zustand/vanilla";
import { ApiError, errorMessage } from "../api/http";
import { getTextFile, saveTextFile } from "../api/textFiles";
import { createSaveGate, type LoadStatus } from "./notebook";

/** Editor montado, dono do texto em edição enquanto existe. */
export interface DocumentEditorBinding {
  /** Texto atual, com as quebras de linha do arquivo. */
  read: () => string;
  /** `text` acabou de ser gravado no disco; devolve se o editor ainda difere dele. */
  saved: (text: string) => boolean;
}

export interface DocumentState {
  /** Caminho atual do documento, relativo à raiz; muda no rename (`setPath`). */
  path: string;
  status: LoadStatus;
  loadError: string | null;
  /** Status HTTP da falha de carregamento (null sem resposta HTTP ou sem erro). */
  loadErrorStatus: number | null;

  /** Conteúdo no disco (último carregamento ou último save). */
  original: string;
  /** Conteúdo em edição sem editor montado; com editor, vale o do editor (`bindEditor`). */
  content: string;
  dirty: boolean;
  readonly: boolean;
  size: number | null;
  mtime: number | null;

  saving: boolean;
  saveError: string | null;
  lastSavedAt: number | null;

  /** (Re)carrega do disco, descartando a edição em memória. */
  load: () => Promise<void>;
  /** Liga o editor montado; o retorno desliga e guarda o texto dele em `content`. */
  bindEditor: (editor: DocumentEditorBinding) => () => void;
  /** O editor mudou o texto; `dirty` é calculado por ele contra o conteúdo no disco. */
  markEdited: (dirty: boolean) => void;
  /** PUT do conteúdo atual. Resolve `true` se gravou. */
  save: () => Promise<boolean>;
  /** Adota o caminho novo após o rename; um carregamento em andamento é refeito nele. */
  setPath: (path: string) => void;
  /** Segura saves novos e resolve quando o PUT em voo termina (antes do rename). */
  pauseSaves: () => Promise<void>;
  /** Libera os saves que esperavam; eles gravam no caminho que valer agora. */
  resumeSaves: () => void;
}

export type DocumentStore = StoreApi<DocumentState>;

const INITIAL = {
  status: "idle" as LoadStatus,
  loadError: null,
  loadErrorStatus: null as number | null,
  original: "",
  content: "",
  dirty: false,
  readonly: false,
  size: null as number | null,
  mtime: null as number | null,
  saving: false,
  saveError: null,
  lastSavedAt: null,
};

export function createDocumentStore(path: string): DocumentStore {
  return createStore<DocumentState>((set, get) => {
    /** Descarta respostas de `load` que chegam depois de outro `load`. */
    let loadToken = 0;
    /** Fora do estado reativo: trocar de editor não deve re-renderizar quem assina o store. */
    let editor: DocumentEditorBinding | null = null;
    const gate = createSaveGate();

    return {
      ...INITIAL,
      path,

      load: async () => {
        const token = ++loadToken;
        // O texto do editor atual é descartado: ao desmontar ele não deve sobrescrever o recarregado.
        editor = null;
        set({ ...INITIAL, status: "loading" });
        // Um rename pode mudar o caminho durante o GET: a resposta (inclusive um 404 do caminho
        // antigo) não vale mais, e o carregamento é refeito no caminho novo.
        const requested = get().path;
        try {
          const file = await getTextFile(requested);
          if (token !== loadToken) return;
          if (get().path !== requested) return get().load();
          set({
            status: "ready",
            original: file.content,
            content: file.content,
            dirty: false,
            readonly: file.readonly,
            size: file.size,
            mtime: file.mtime,
          });
        } catch (err) {
          if (token !== loadToken) return;
          if (get().path !== requested) return get().load();
          set({
            status: "error",
            loadError: errorMessage(err),
            loadErrorStatus: err instanceof ApiError ? err.status : null,
          });
        }
      },

      bindEditor: (bound) => {
        editor = bound;
        return () => {
          if (editor !== bound) return;
          editor = null;
          if (get().status === "ready") set({ content: bound.read() });
        };
      },

      markEdited: (dirty) => {
        const s = get();
        if (s.status !== "ready" || s.readonly) return;
        if (s.dirty !== dirty || s.saveError !== null) set({ dirty, saveError: null });
      },

      save: async () => {
        // Rename em andamento: grava depois dele, já no caminho novo.
        for (let wait = gate.ready(); wait; wait = gate.ready()) await wait;
        const s = get();
        if (s.status !== "ready" || s.readonly || s.saving) return false;
        const sent = editor ? editor.read() : s.content;
        set({ saving: true, saveError: null });
        try {
          const request = saveTextFile(s.path, sent);
          gate.track(request);
          const file = await request;
          // O editor pode ter desmontado (troca de aba) ou mudado durante o PUT.
          const dirty = editor ? editor.saved(sent) : get().content !== sent;
          set({
            saving: false,
            lastSavedAt: Date.now(),
            original: sent,
            dirty,
            size: file.size,
            mtime: file.mtime,
          });
          return true;
        } catch (err) {
          const msg =
            err instanceof ApiError && err.status === 422
              ? "This file is read-only and cannot be saved."
              : err instanceof ApiError && err.status === 400
                ? err.detail != null && err.detail !== ""
                  ? err.message
                  : "The text contains invalid characters and cannot be saved."
                : err instanceof ApiError && err.status === 413
                  ? "The file is too large to save (limit: 2 MiB)."
                  : `Failed to save: ${errorMessage(err)}`;
          set({ saving: false, saveError: msg });
          return false;
        }
      },

      setPath: (next) => {
        // Um GET em voo no caminho antigo percebe a troca ao responder e se refaz no novo (`load`).
        if (get().path !== next) set({ path: next });
      },

      pauseSaves: () => gate.pause(),

      resumeSaves: () => gate.resume(),
    };
  });
}
