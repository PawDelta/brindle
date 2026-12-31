import { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { Compartment, EditorState, StateEffect, StateField } from "@codemirror/state";
import { Decoration, EditorView, keymap, lineNumbers, type DecorationSet } from "@codemirror/view";
import { useLayoutEffect, useRef, useState } from "react";
import { field, main, quiet } from "../../components/ui";
import { CODE_PREVIEW_BYTES, highlightCode } from "./codeHighlight";
import { codeLanguages, defaultCodeName, filenameLanguage, terraform } from "./codeLanguages";

export interface CodeDraft {
  text: string;
  language: string;
}

let lastLanguage = "";
const readOnly = new Compartment();
const markCode = StateEffect.define<DecorationSet>();
const highlighting = StateField.define<DecorationSet>({
  create: () => Decoration.none,
  update: (marks, transaction) => transaction.effects.find((effect) => effect.is(markCode))?.value
    ?? (transaction.docChanged ? Decoration.none : marks),
  provide: (state) => EditorView.decorations.from(state),
});
const editorTheme = EditorView.theme({
  "&": { fontFamily: "var(--mono)", fontSize: "13px", color: "var(--ink)" },
  ".cm-content, .cm-gutter": { minHeight: "8rem" },
  ".cm-scroller": { maxHeight: "26vh", overflow: "auto", fontFamily: "inherit" },
  ".cm-gutters": { backgroundColor: "var(--surface-2)", color: "var(--ink-3)", borderColor: "var(--line)" },
  ".cm-cursor": { borderLeftColor: "var(--ink)" },
});

export default function CodeEditor({ initial, onAttach, onClose }: {
  initial?: CodeDraft & { name: string };
  onAttach(file: File, code: CodeDraft): Promise<boolean>;
  onClose(): void;
}) {
  const [name, setName] = useState(initial?.name ?? "");
  const [selected, setSelected] = useState(initial?.language);
  const inferred = terraform(name) ? "Terraform" : filenameLanguage(name)?.name;
  const language = selected ?? inferred ?? lastLanguage;
  const [search, setSearch] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [saving, setSaving] = useState(false);
  const [hasCode, setHasCode] = useState(!!initial?.text);
  const host = useRef<HTMLDivElement>(null);
  const editor = useRef<EditorView>(null);
  const keep = useRef<HTMLButtonElement>(null);
  const scheduleHighlight = useRef<() => void>(undefined);
  useLayoutEffect(() => {
    const view = new EditorView({
      parent: host.current!,
      state: EditorState.create({
        doc: initial?.text,
        extensions: [lineNumbers(), history(), readOnly.of([]), highlighting,
          EditorView.updateListener.of((update) => {
            if (update.docChanged) {
              setHasCode(update.state.doc.length > 0);
              scheduleHighlight.current?.();
            }
          }),
          keymap.of([indentWithTab, ...defaultKeymap, ...historyKeymap]),
          EditorView.contentAttributes.of({ "aria-label": "Code", spellcheck: "false" }), editorTheme],
      }),
    });
    editor.current = view;
    view.focus();
    return () => {
      editor.current = null;
      view.destroy();
    };
  }, [initial]);
  useLayoutEffect(() => {
    const view = editor.current;
    if (!view) return;
    let delay: number;
    let cancel: (() => void) | undefined;
    const stop = () => {
      window.clearTimeout(delay);
      cancel?.();
    };
    const schedule = () => {
      stop();
      const doc = view.state.doc;
      if (!language || !doc.length || doc.length > CODE_PREVIEW_BYTES) return;
      delay = window.setTimeout(() => {
        cancel = highlightCode(doc.toString(), language, (spans) => {
          if (view.state.doc !== doc) return;
          view.dispatch({ effects: markCode.of(Decoration.set(spans.map(([from, to, className]) =>
            Decoration.mark({ class: className }).range(from, to)))) });
        });
      }, 150);
    };
    view.dispatch({ effects: markCode.of(Decoration.none) });
    scheduleHighlight.current = schedule;
    schedule();
    return () => {
      scheduleHighlight.current = undefined;
      stop();
    };
  }, [initial, language]);
  useLayoutEffect(() => {
    if (confirm) keep.current?.focus();
  }, [confirm]);

  const close = () => {
    if (saving) return;
    if ((editor.current?.state.doc.toString() ?? "") !== (initial?.text ?? "")) setConfirm(true);
    else onClose();
  };
  const save = async () => {
    if (!editor.current || !hasCode || saving) return;
    const view = editor.current;
    const text = view.state.doc.toString();
    view.dispatch({ effects: readOnly.reconfigure([EditorState.readOnly.of(true), EditorView.editable.of(false)]) });
    setSaving(true);
    const attached = await onAttach(new File([text], name.trim() || defaultCodeName(language), { type: "text/plain" }), { text, language });
    if (attached) {
      lastLanguage = language;
      onClose();
    } else if (editor.current === view) {
      view.dispatch({ effects: readOnly.reconfigure([]) });
      setSaving(false);
      view.focus();
    }
  };
  const query = search.trim().toLowerCase();
  return <div role="dialog" aria-label="Attach code"
    className="absolute bottom-full left-0 z-20 mb-2 grid w-full gap-2 rounded-md border border-line-strong bg-field p-3 shadow-lg"
    onKeyDown={(event) => {
      event.stopPropagation();
      if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
      event.preventDefault();
      if (confirm) { setConfirm(false); editor.current?.focus(); }
      else close();
    }}>
    <div className="grid grid-cols-2 gap-2 text-xs">
      <label className="grid gap-1">File name
        <input className={field} value={name} placeholder={defaultCodeName(language)} disabled={saving}
          onChange={(event) => {
            const next = event.target.value;
            setName(next);
            if (terraform(next) || filenameLanguage(next)) setSelected(undefined);
          }} />
      </label>
      <label className="grid gap-1">Search languages
        <input className={field} type="search" value={search} disabled={saving} onChange={(event) => setSearch(event.target.value)} />
      </label>
      <label className="col-span-2 grid gap-1">Language
        <select className={field} value={language} disabled={saving} onChange={(event) => setSelected(event.target.value)}>
          {(!language || !query || "plain text".includes(query)) && <option value="">Plain text</option>}
          {codeLanguages.filter((item) => item.name === language || item.alias.some((alias) => alias.includes(query)))
            .map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}
          {(language === "Terraform" || "terraform".includes(query)) && <option value="Terraform">Terraform (plain text)</option>}
        </select>
      </label>
    </div>
    <div ref={host} className="min-w-0 rounded border border-line" />
    {confirm ? <div role="alertdialog" aria-label="Discard code changes?" className="flex items-center justify-end gap-2 text-sm">
      <button ref={keep} type="button" className={quiet} onClick={() => { setConfirm(false); editor.current?.focus(); }}>Keep editing</button>
      <button type="button" className={main} onClick={onClose}>Discard</button>
    </div> : <div className="flex justify-end gap-2">
      <button type="button" className={quiet} disabled={saving} onClick={close}>Cancel</button>
      <button type="button" className={main} disabled={saving || !hasCode} onClick={() => void save()}>Attach</button>
    </div>}
  </div>;
}
