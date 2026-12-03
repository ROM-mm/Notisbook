/**
 * Janela Settings: `<dialog>` modal (`showModal`) em tela cheia, cobrindo o app inteiro (Banner incluído); a
 * tela de baixo (notebook, documento, Home) segue montada. Aberta enquanto a URL é de Settings
 * (`state/router.ts`): a aba ativa vem da rota e trocar de aba substitui a URL na mesma entrada do histórico.
 * Abas horizontais no padrão do `InfoPanelShell` (←/→, Home/End, ativação automática); Integrations fica
 * desabilitada ("Coming soon") e o teclado a pula. Cada aba monta na primeira visita e continua montada,
 * oculta, até a janela fechar; a Appearance mostra ● enquanto tem pendente (`state/settings.ts`).
 * ✕, Esc e F3 pedem o fechamento por `requestCloseSettings`, e o Voltar do navegador passa pela mesma guarda
 * (`setSettingsCloseGuard`): com pendente, abre a confirmação Keep editing / Discard / Apply.
 */
import { type KeyboardEvent, type ReactNode, type SyntheticEvent, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { closeSettings, useRouter } from "../../state/router";
import {
  applyAndCloseSettings,
  discardAndCloseSettings,
  FONT_FIELDS,
  hasPendingSettings,
  isApplyKey,
  keepEditingSettings,
  requestCloseSettings,
  selectSettingsTab,
  type SettingsTab,
  settingsTabOf,
  usePendingFontSlots,
  useSettings,
} from "../../state/settings";
import dlg from "../../styles/dialog.module.css";
import panelStyles from "../data/DataPanel.module.css";
import { AppearancePage } from "../appearance/AppearancePage";
import { CloseIcon } from "../shell/icons";
import { RuntimesSettings } from "./RuntimesSettings";
import styles from "./SettingsDialog.module.css";

const TAB_IDS = ["appearance", "runtimes", "integrations"] as const;
type TabId = (typeof TAB_IDS)[number];

const TAB_LABELS: Record<TabId, string> = { appearance: "Appearance", runtimes: "Runtimes", integrations: "Integrations" };

function isEnabled(id: TabId): id is SettingsTab {
  return id !== "integrations";
}

const ENABLED_TABS: readonly SettingsTab[] = TAB_IDS.filter(isEnabled);

/** Aba de destino de ←/→ (vizinha habilitada, circular) ou Home/End a partir de `from`; null para outras teclas. */
function tabForKey(from: TabId, key: string): SettingsTab | null {
  if (key === "Home") return ENABLED_TABS[0] ?? null;
  if (key === "End") return ENABLED_TABS[ENABLED_TABS.length - 1] ?? null;
  const step = key === "ArrowRight" ? 1 : key === "ArrowLeft" ? -1 : 0;
  if (step === 0) return null;
  const n = TAB_IDS.length;
  const start = TAB_IDS.indexOf(from);
  for (let k = 1; k < n; k++) {
    const id = TAB_IDS[(((start + step * k) % n) + n) % n];
    if (id !== undefined && isEnabled(id)) return id;
  }
  return null;
}

export function SettingsDialog() {
  const tab = useRouter((s) => settingsTabOf(s.settings));
  return tab ? <SettingsWindow tab={tab} /> : null;
}

/**
 * Teclado da janela, na fase de bolha do window (chega só o que nenhum controle consumiu, como a lista de fontes e o
 * combo de runtime, e também o Esc com o foco caído no <body>; o Esc de um diálogo aninhado de uma aba é dele):
 * - Esc e F3 pedem o fechamento; com a confirmação aberta, Esc é Keep editing. Cancelar o keydown do Esc impede o
 *   pedido de fechamento nativo do <dialog>, que no 2º Esc seguido sem interação o Chrome atende sem `cancel` cancelável.
 * - F5 e ⌘S aplicam pela aba Appearance ativa; nas outras abas, ou com a confirmação aberta, são engolidos aqui, sem
 *   recarregar a página (o pendente se perderia) nem abrir "Salvar página".
 */
function SettingsWindow({ tab }: { tab: SettingsTab }) {
  const ref = useRef<HTMLDialogElement>(null);
  const tabRefs = useRef(new Map<TabId, HTMLButtonElement>());
  const initialTab = useRef(tab);
  // Aba escolhida pelo teclado: o foco fica nela mesmo que o conteúdo, ao montar, puxe o foco (a Appearance foca o 1º campo).
  const keyboardTab = useRef<SettingsTab | null>(null);
  const [mounted, setMounted] = useState<readonly SettingsTab[]>([tab]);
  if (!mounted.includes(tab)) setMounted([...mounted, tab]);

  // Layout effect: abre antes dos efeitos do conteúdo, então o foco inicial que a aba pede já encontra a janela aberta.
  useLayoutEffect(() => {
    const d = ref.current;
    if (!d) return;
    d.showModal();
    tabRefs.current.get(initialTab.current)?.focus();
    // `close()` devolve o foco a quem o tinha antes de a janela abrir.
    return () => {
      if (d.open) d.close();
    };
  }, []);

  useEffect(() => {
    if (keyboardTab.current !== tab) return;
    keyboardTab.current = null;
    tabRefs.current.get(tab)?.focus();
  }, [tab]);

  // Esc/F3 fecham e F5/⌘S aplicam ou são engolidos (detalhes no docstring do componente).
  useEffect(() => {
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing) return;
      const confirmingNow = useSettings.getState().confirmingClose;
      if (isApplyKey(e)) {
        if (tab !== "appearance" || confirmingNow) e.preventDefault();
        return;
      }
      if (e.key !== "Escape" && e.key !== "F3") return;
      const owner = e.target instanceof Element ? e.target.closest("dialog") : null;
      if (owner !== null && owner !== ref.current && !owner.hasAttribute("data-settings-confirm")) return;
      e.preventDefault();
      if (e.repeat) return;
      if (!confirmingNow) requestCloseSettings();
      else if (e.key === "Escape") keepEditingSettings();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [tab]);

  const onTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>, from: TabId) => {
    const next = tabForKey(from, e.key);
    if (!next) return;
    e.preventDefault();
    tabRefs.current.get(next)?.focus();
    if (next === tab) return;
    keyboardTab.current = next;
    selectSettingsTab(next);
  };

  // Pedido de fechamento nativo que o keydown não barrou: vira `requestCloseSettings` (a URL é quem fecha a janela).
  // Sem `cancel` cancelável, o navegador fecha o <dialog> de qualquer jeito e quem trata é o `onClose`. `cancel`/`close`
  // de um <dialog> aninhado (os da aba Runtimes e a confirmação) também chegam aqui pela árvore do React e são ignorados.
  const onCancel = (e: SyntheticEvent<HTMLDialogElement>) => {
    if (e.target !== e.currentTarget) return;
    e.preventDefault();
    if (e.cancelable) requestCloseSettings();
  };
  // O navegador fechou o <dialog> sem a URL mudar: com pendente, ele reabre (o pendente fica; o próximo ✕/Esc/F3
  // pergunta); sem pendente, a URL acompanha.
  const onClose = (e: SyntheticEvent<HTMLDialogElement>) => {
    const d = e.currentTarget;
    if (e.target !== d || d.open) return;
    if (hasPendingSettings()) d.showModal();
    else closeSettings();
  };

  const panel = (id: SettingsTab, content: ReactNode) =>
    mounted.includes(id) ? (
      <div
        role="tabpanel"
        id={`settings-panel-${id}`}
        aria-labelledby={`settings-tab-${id}`}
        className={styles.panel}
        hidden={id !== tab}
        tabIndex={-1}
      >
        {content}
      </div>
    ) : null;

  return (
    // tabIndex=-1: clicar numa área sem foco mantém o foco na janela, em vez de deixá-lo cair no <body>. Os atalhos
    // do app por baixo não agem com ela aberta de qualquer forma (`isSettingsOpen` nos listeners deles).
    <dialog
      ref={ref}
      className={`${dlg.dialog} ${styles.window}`}
      aria-labelledby="settings-title"
      data-testid="settings-dialog"
      tabIndex={-1}
      onCancel={onCancel}
      onClose={onClose}
    >
      <header className={`${dlg.head} ${styles.head}`}>
        <h2 id="settings-title" className={dlg.title}>
          Settings
        </h2>
        <button
          type="button"
          className={styles.close}
          aria-label="Close Settings"
          title="Close (Esc)"
          data-testid="settings-close"
          onClick={() => requestCloseSettings()}
        >
          <CloseIcon size={14} />
        </button>
      </header>
      <div className={styles.tabs} role="tablist" aria-label="Settings sections" aria-orientation="horizontal">
        {TAB_IDS.map((id) => {
          const selected = id === tab;
          const enabled = isEnabled(id);
          return (
            <button
              key={id}
              ref={(el) => {
                if (el) tabRefs.current.set(id, el);
                else tabRefs.current.delete(id);
              }}
              type="button"
              role="tab"
              id={`settings-tab-${id}`}
              aria-selected={selected}
              aria-controls={enabled && mounted.includes(id) ? `settings-panel-${id}` : undefined}
              aria-disabled={enabled ? undefined : true}
              tabIndex={selected ? 0 : -1}
              className={styles.tab}
              data-testid={`settings-tab-${id}`}
              onClick={() => {
                if (enabled && id !== tab) selectSettingsTab(id);
              }}
              onKeyDown={(e) => onTabKeyDown(e, id)}
            >
              {TAB_LABELS[id]}
              {id === "appearance" ? <PendingMark /> : null}
              {enabled ? null : <span className={styles.soon}>Coming soon</span>}
            </button>
          );
        })}
      </div>
      {panel("appearance", <AppearancePage tabActive={tab === "appearance"} />)}
      {panel("runtimes", <RuntimesSettings />)}
      <CloseConfirmHost />
    </dialog>
  );
}

// ● e confirmação assinam o pendente por conta própria: digitar uma fonte não re-renderiza a janela inteira.

/** ● da aba Appearance enquanto ela tem alteração não aplicada. */
function PendingMark() {
  const pending = usePendingFontSlots();
  if (pending.length === 0) return null;
  return (
    <>
      <span className={styles.dot} aria-hidden="true" title="Pending changes" data-testid="settings-tab-pending">
        ●
      </span>
      <span className="visually-hidden"> (pending changes)</span>
    </>
  );
}

function CloseConfirmHost() {
  const confirming = useSettings((s) => s.confirmingClose);
  return confirming ? <CloseConfirm /> : null;
}

/**
 * Confirmação "Unsaved changes" ao fechar a janela com pendente (aninhada nela, no padrão do `ConfirmDialog`).
 * Montada enquanto `confirmingClose`; abre com o foco em Apply. Esc e ✕ equivalem a Keep editing.
 */
function CloseConfirm() {
  const pending = usePendingFontSlots();
  const fields = FONT_FIELDS.filter((f) => pending.includes(f.slot)).map((f) => f.label);
  const ref = useRef<HTMLDialogElement>(null);
  const applyRef = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  const descId = useId();

  useLayoutEffect(() => {
    const d = ref.current;
    if (!d) return;
    d.showModal();
    applyRef.current?.focus();
    // `close()` devolve o foco a quem o tinha na janela antes da confirmação.
    return () => {
      if (d.open) d.close();
    };
  }, []);

  return (
    <dialog
      ref={ref}
      className={`${dlg.dialog} ${panelStyles.confirmDialog}`}
      aria-labelledby={titleId}
      aria-describedby={descId}
      data-testid="settings-confirm-close"
      data-settings-confirm=""
      onCancel={(e) => {
        e.preventDefault();
        keepEditingSettings();
      }}
      // Fechada pelo navegador (pedido de fechamento sem `cancel` cancelável): o estado acompanha.
      onClose={(e) => {
        if (!e.currentTarget.open) keepEditingSettings();
      }}
    >
      <div className={dlg.head}>
        <h2 id={titleId} className={dlg.title}>
          Unsaved changes
        </h2>
        <button type="button" className="btn btn-ghost" aria-label="Keep editing" onClick={keepEditingSettings}>
          ✕
        </button>
      </div>
      <div className={panelStyles.dialogBody}>
        <p id={descId}>These sections have changes that were not applied:</p>
        <ul className={styles.confirmList}>
          <li>
            <b>Appearance</b> · {fields.join(", ")}
          </li>
        </ul>
        <p>Apply them before closing Settings?</p>
      </div>
      <div className={dlg.foot}>
        <button type="button" className="btn" data-testid="settings-confirm-keep" onClick={keepEditingSettings}>
          Keep editing
        </button>
        <button
          type="button"
          className={`btn ${panelStyles.confirmDanger}`}
          data-testid="settings-confirm-discard"
          onClick={discardAndCloseSettings}
        >
          Discard
        </button>
        <button
          ref={applyRef}
          type="button"
          className="btn btn-primary"
          data-testid="settings-confirm-apply"
          onClick={applyAndCloseSettings}
        >
          Apply
        </button>
      </div>
    </dialog>
  );
}
