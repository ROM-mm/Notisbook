/**
 * Store de UM documento de texto aberto (zustand vanilla, uma instância por aba de documento).
 * `createDocumentStore(path)` cria a instância; o registro das abas fica em `state/workspace.ts`
 * (`DocumentEntry`). A página do editor lê e escreve só por aqui.
 *
 * - `original`: conteúdo como está no disco (último GET ou último PUT bem-sucedido).
 * - `content`: conteúdo em edição; `dirty` = `content !== original`.
 * - `readonly` (do backend): não UTF-8 ou acima de 2 MiB → `save` recusa sem request.
 * - `save`: PUT grava por cima (última escrita vence). Edições feitas durante o PUT continuam
 *   `dirty` em relação ao que foi gravado.
 * - `load`: (re)carrega do disco descartando a edição em memória (confirmar é da UI).
 *
 * Este módulo não toca `window` nem o DOM.
 */
import { createStore, type StoreApi } from "zustand/vanilla";
import { ApiError, errorMessage } from "../api/http";
import { getTextFile, saveTextFile } from "../api/textFiles";
import type { LoadStatus } from "./notebook";

export interface DocumentState {
  /** Caminho do documento desta instância (fixo, relativo à raiz). */
  path: string;
  status: LoadStatus;
  loadError: string | null;
  /** Status HTTP da falha de carregamento (null sem resposta HTTP ou sem erro). */
  loadErrorStatus: number | null;

  /** Conteúdo no disco (último carregamento ou último save). */
  original: string;
  /** Conteúdo em edição. */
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
  setContent: (content: string) => void;
  /** PUT do conteúdo atual. Resolve `true` se gravou. */
  save: () => Promise<boolean>;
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

    return {
      ...INITIAL,
      path,

      load: async () => {
        const token = ++loadToken;
        set({ ...INITIAL, status: "loading" });
        try {
          const file = await getTextFile(path);
          if (token !== loadToken) return;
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
          set({
            status: "error",
            loadError: errorMessage(err),
            loadErrorStatus: err instanceof ApiError ? err.status : null,
          });
        }
      },

      setContent: (content) => {
        const s = get();
        if (s.status !== "ready" || s.readonly || s.content === content) return;
        set({ content, dirty: content !== s.original, saveError: null });
      },

      save: async () => {
        const s = get();
        if (s.status !== "ready" || s.readonly || s.saving) return false;
        const sent = s.content;
        set({ saving: true, saveError: null });
        try {
          const file = await saveTextFile(path, sent);
          set((cur) => ({
            saving: false,
            lastSavedAt: Date.now(),
            original: sent,
            dirty: cur.content !== sent,
            size: file.size,
            mtime: file.mtime,
          }));
          return true;
        } catch (err) {
          const msg =
            err instanceof ApiError && err.status === 422
              ? "This file is read-only and cannot be saved."
              : err instanceof ApiError && err.status === 413
                ? "The file is too large to save (limit: 2 MiB)."
                : `Failed to save: ${errorMessage(err)}`;
          set({ saving: false, saveError: msg });
          return false;
        }
      },
    };
  });
}
