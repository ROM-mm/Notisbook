/**
 * Arquivos de texto editáveis (`/api/text-files/{path}`, caminho relativo à raiz do FILES).
 * Só as extensões de `TEXT_FILE_EXTENSIONS`; `.ipynb` nunca abre como texto (vai pelo store de
 * notebooks). O cabeçalho `X-Notisbook-Root-Generation` sai em todo request (`api/http.ts`);
 * raiz trocada noutra janela → 409 `root_changed`.
 *
 * Códigos: 400 caminho inválido/oculto ou, no PUT, conteúdo com caracteres que não viram UTF-8,
 * 403 fora da raiz, 404 inexistente, 409 `root_changed` ou POST em arquivo existente, 413 arquivo
 * > 20 MiB (GET) ou conteúdo > 2 MiB (PUT), 415 extensão fora da lista, 422 PUT em arquivo só
 * leitura.
 */
import { NOTEBOOK_EXT } from "../lib/paths";
import { encodePath, request } from "./http";

export interface TextFile {
  /** Caminho relativo à raiz. */
  path: string;
  content: string;
  /** Não UTF-8 (bytes inválidos substituídos) ou acima de 2 MiB: abre, mas não grava. */
  readonly: boolean;
  size: number;
  /** Epoch em segundos (float). */
  mtime: number;
}

/** Extensões que abrem no editor de texto (em minúsculas). */
export const TEXT_FILE_EXTENSIONS = [".txt", ".sql", ".yaml", ".yml", ".json", ".py"] as const;

/** Extensões aceitas por "New file…", para mensagens: as de texto e `.ipynb` (que cria notebook). */
export const NEW_FILE_HINT = `${TEXT_FILE_EXTENSIONS.join(", ")} or .ipynb`;

/** O caminho tem uma extensão editável como texto? */
export function isTextFilePath(path: string): boolean {
  const lower = path.toLowerCase();
  return TEXT_FILE_EXTENSIONS.some((ext) => lower.endsWith(ext));
}

/**
 * O que "New file…" cria a partir do nome: `"text"` (extensão de `TEXT_FILE_EXTENSIONS`),
 * `"notebook"` (`.ipynb`, só em minúsculas, como o backend) ou `null` (extensão recusada — nada é
 * enviado ao backend).
 */
export function newFileKind(name: string): "text" | "notebook" | null {
  if (isTextFilePath(name)) return "text";
  return name.endsWith(NOTEBOOK_EXT) ? "notebook" : null;
}

export function getTextFile(path: string, signal?: AbortSignal): Promise<TextFile> {
  return request<TextFile>(`/api/text-files/${encodePath(path)}`, { signal });
}

/** Grava por cima (última escrita vence); o arquivo precisa existir. */
export function saveTextFile(path: string, content: string): Promise<TextFile> {
  return request<TextFile>(`/api/text-files/${encodePath(path)}`, { method: "PUT", body: { content } });
}

/** Cria o arquivo com o modelo básico da extensão (201); a pasta-pai precisa existir. */
export function createTextFile(path: string): Promise<TextFile> {
  return request<TextFile>(`/api/text-files/${encodePath(path)}`, { method: "POST" });
}
