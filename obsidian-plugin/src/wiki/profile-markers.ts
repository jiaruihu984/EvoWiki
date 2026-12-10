/**
 * 我的背景's line markers (`<!--evowiki:derived <id> <version>-->`, goals/profile_note.py) tell the server which lines
 * it derived; Reading view already hides HTML comments, Live Preview shows them as text. Here Live Preview hides those
 * lines (an atomic block, so the cursor steps over them). Source mode and the file stay as they are.
 */
import { type EditorState, type Extension, RangeSetBuilder, StateField } from "@codemirror/state";
import { Decoration, type DecorationSet, EditorView } from "@codemirror/view";
import { editorLivePreviewField } from "obsidian";

const MARKER = /^<!--evowiki:derived [a-f0-9]{16} [a-f0-9]{16}-->$/;

function build(state: EditorState): DecorationSet {
  const b = new RangeSetBuilder<Decoration>();
  if (!state.field(editorLivePreviewField, false)) return b.finish();
  const doc = state.doc;
  for (let n = 1; n <= doc.lines; n++) {
    const line = doc.line(n);
    if (!MARKER.test(line.text.trim())) continue;
    b.add(line.from, line.to, Decoration.replace({ block: true }));   // a whole-line block: no empty row is left
  }
  return b.finish();
}

const markers = StateField.define<DecorationSet>({
  create: build,
  update: (v, tr) => (tr.docChanged || tr.startState.field(editorLivePreviewField, false) !== tr.state.field(editorLivePreviewField, false) ? build(tr.state) : v),
  provide: (f) => [EditorView.decorations.from(f), EditorView.atomicRanges.of((view) => view.state.field(f))],
});

export function profileMarkersExtension(): Extension {
  return markers;
}
