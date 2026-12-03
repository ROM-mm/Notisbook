/**
 * Janela Settings (`components/settings/SettingsDialog.tsx`): abas, a última usada, o pendente da aba
 * Appearance e a guarda de fechamento. A janela está aberta enquanto a URL é de Settings (`settings` em
 * `state/router.ts`); a aba vem dela.
 *
 * O pendente da Appearance vive aqui, fora do painel: sobrevive à troca de aba e a janela o enxerga (● na
 * aba, guarda). Validar, aplicar e persistir continuam com `useAppearance.apply` (`state/appearance.ts`).
 * Fechar com pendente (✕, Esc, F3 ou Voltar do navegador) abre a confirmação Keep editing / Discard / Apply;
 * sem pendente, fecha direto. Ao fechar, o próximo abrir começa limpo. Recarregar ou fechar a aba do navegador
 * com pendente passa pela confirmação do próprio navegador (`beforeunload`).
 */
import { create } from "zustand";
import { type Appearance, type FontSlot, useAppearance } from "./appearance";
import {
  closeSettings,
  isSettingsOpen,
  openAppearance,
  openSettings,
  type Route,
  setSettingsCloseGuard,
  useRouter,
} from "./router";

/** Abas navegáveis da janela (Integrations ainda não tem conteúdo). */
export type SettingsTab = "appearance" | "runtimes";

/** Aba da janela Settings que a rota mostra (null: janela fechada). */
export function settingsTabOf(route: Route | null): SettingsTab | null {
  if (route?.view === "appearance") return "appearance";
  if (route?.view === "settings") return "runtimes";
  return null;
}

// Fonte única dos campos de fonte: o `satisfies` faz o compilador acusar slot de `FontSlot` faltante ou a mais.
const FONT_TEXT = {
  interface: { label: "Interface", caption: "menus, panels, dialogs" },
  code: { label: "Code cell + outputs", caption: "also tables and monospaced text" },
  markdown: { label: "Markdown", caption: "cell text" },
} satisfies Record<FontSlot, { label: string; caption: string }>;

/** Campos de fonte, na ordem da aba Appearance (a confirmação de fechamento da janela usa os mesmos rótulos). */
export const FONT_FIELDS: readonly { slot: FontSlot; label: string; caption: string }[] = (
  Object.keys(FONT_TEXT) as FontSlot[]
).map((slot) => ({ slot, ...FONT_TEXT[slot] }));

const FONT_SLOTS: readonly FontSlot[] = FONT_FIELDS.map((f) => f.slot);

interface SettingsState {
  /** Última aba mostrada pela janela (só em memória); ⌘, e o menu reabrem nela. */
  lastTab: SettingsTab;
  /** Fontes em edição na aba Appearance; sem pendente, iguais às aplicadas (`useAppearance.current`). */
  fonts: Appearance;
  /** Campo que o último Apply recusou (nome inválido): objeto novo a cada recusa, para a aba mostrar o erro. */
  rejectedFont: { slot: FontSlot } | null;
  /** Confirmação "Unsaved changes" aberta sobre a janela. */
  confirmingClose: boolean;
}

function appliedFonts(): Appearance {
  return { ...useAppearance.getState().current };
}

export const useSettings = create<SettingsState>(() => ({
  lastTab: settingsTabOf(useRouter.getState().settings) ?? "appearance",
  fonts: appliedFonts(),
  rejectedFont: null,
  confirmingClose: false,
}));

/**
 * Assina o fechamento da janela Settings (a URL deixou de ser de Settings); devolve o cancelamento. A tela de
 * baixo não remonta ao fechá-la: quem depende do que mudou lá dentro (a Home, com os runtimes) relê por aqui.
 */
export function onSettingsClose(listener: () => void): () => void {
  return useRouter.subscribe((s, prev) => {
    if (s.settings === null && prev.settings !== null) listener();
  });
}

useRouter.subscribe((s) => {
  const tab = settingsTabOf(s.settings);
  if (tab !== null && tab !== useSettings.getState().lastTab) useSettings.setState({ lastTab: tab });
});

onSettingsClose(() => useSettings.setState({ fonts: appliedFonts(), rejectedFont: null, confirmingClose: false }));

// Outra aba do navegador aplicou fontes: slots sem edição pendente acompanham `current`; os editados ficam.
useAppearance.subscribe((s, prev) => {
  if (s.current === prev.current) return;
  const { fonts } = useSettings.getState();
  const next = { ...fonts };
  for (const slot of FONT_SLOTS) if (fonts[slot] === prev.current[slot]) next[slot] = s.current[slot];
  if (FONT_SLOTS.some((slot) => next[slot] !== fonts[slot])) useSettings.setState({ fonts: next });
});

/** Slots com edição pendente (comparação literal, a mesma dos selos `pending` da aba). */
export function pendingFontSlots(fonts: Appearance, current: Appearance): FontSlot[] {
  return FONT_SLOTS.filter((slot) => fonts[slot] !== current[slot]);
}

/** Slots com edição pendente, reativo (● da aba e lista da confirmação). */
export function usePendingFontSlots(): FontSlot[] {
  const fonts = useSettings((s) => s.fonts);
  const current = useAppearance((s) => s.current);
  return pendingFontSlots(fonts, current);
}

/** True se alguma seção da janela tem alteração não aplicada (hoje, só a Appearance). */
export function hasPendingSettings(): boolean {
  return pendingFontSlots(useSettings.getState().fonts, useAppearance.getState().current).length > 0;
}

export function setFont(slot: FontSlot, value: string): void {
  useSettings.setState((s) => ({ fonts: { ...s.fonts, [slot]: value } }));
}

/** Troca todos os campos pendentes (Reset to defaults); nada muda no app até aplicar. */
export function setFonts(fonts: Appearance): void {
  useSettings.setState({ fonts: { ...fonts } });
}

/** Descarta o pendente da Appearance; devolve se havia o que descartar. */
export function discardFonts(): boolean {
  const had = hasPendingSettings();
  useSettings.setState({ fonts: appliedFonts() });
  return had;
}

/** Teclas de aplicar o pendente da Appearance: F5 ou ⌘S/Ctrl+S (a janela as engole fora da aba Appearance). */
export function isApplyKey(e: KeyboardEvent): boolean {
  return e.key === "F5" || (e.key.toLowerCase() === "s" && (e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey);
}

/** Aplica o pendente da Appearance; com nome inválido nada muda, `rejectedFont` aponta o campo e devolve false. */
export function applyFonts(): boolean {
  const result = useAppearance.getState().apply(useSettings.getState().fonts);
  if (!result.ok) {
    useSettings.setState({ rejectedFont: { slot: result.slot } });
    return false;
  }
  useSettings.setState({ fonts: result.applied, rejectedFont: null });
  return true;
}

/** Mostra a aba `tab` (com a janela aberta, troca na mesma entrada do histórico). */
export function selectSettingsTab(tab: SettingsTab): void {
  if (tab === "runtimes") openSettings();
  else openAppearance();
}

/** ⌘, e o botão Settings do menu: abrem a janela na última aba usada (1ª vez, Appearance); com ela aberta, nada fazem. */
export function openSettingsWindow(): void {
  if (isSettingsOpen()) return;
  selectSettingsTab(useSettings.getState().lastTab);
}

/** Com pendente, abre a confirmação e devolve true (a janela fica aberta); sem pendente, devolve false. */
function askBeforeClosing(): boolean {
  if (!hasPendingSettings()) return false;
  if (!useSettings.getState().confirmingClose) useSettings.setState({ confirmingClose: true });
  return true;
}

setSettingsCloseGuard(() => !askBeforeClosing());

// Recarregar ou fechar a aba do navegador com pendente na janela: o navegador pede confirmação antes de perdê-lo.
window.addEventListener("beforeunload", (e) => {
  if (!isSettingsOpen() || !hasPendingSettings()) return;
  e.preventDefault();
  e.returnValue = "";
});

/** ✕, Esc e F3: fecham a janela; com pendente, perguntam antes. Com a confirmação aberta, nada fazem. */
export function requestCloseSettings(): void {
  if (!isSettingsOpen() || useSettings.getState().confirmingClose) return;
  if (!askBeforeClosing()) closeSettings();
}

/** Keep editing (também Esc e ✕ da confirmação): a janela e o pendente ficam. */
export function keepEditingSettings(): void {
  useSettings.setState({ confirmingClose: false });
}

/** Discard: descarta o pendente e fecha a janela. */
export function discardAndCloseSettings(): void {
  useSettings.setState({ fonts: appliedFonts(), confirmingClose: false });
  closeSettings();
}

/** Apply: aplica e fecha; com nome inválido, a janela fica aberta na aba Appearance, que mostra o erro. */
export function applyAndCloseSettings(): void {
  useSettings.setState({ confirmingClose: false });
  if (applyFonts()) closeSettings();
  else if (settingsTabOf(useRouter.getState().settings) !== "appearance") selectSettingsTab("appearance");
}
