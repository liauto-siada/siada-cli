import { baseKeymap, chainCommands, lift, setBlockType, toggleMark, wrapIn } from 'prosemirror-commands';
import { closeHistory, history, redo, undo } from 'prosemirror-history';
import { keymap } from 'prosemirror-keymap';
import { MarkdownParser, defaultMarkdownParser, defaultMarkdownSerializer, schema } from 'prosemirror-markdown';
import { liftListItem, splitListItem, wrapInList } from 'prosemirror-schema-list';
import { EditorState, Selection } from 'prosemirror-state';
import { EditorView } from 'prosemirror-view';

const { nodes, marks } = schema;
const parser = new MarkdownParser(schema, defaultMarkdownParser.tokenizer, {
  ...defaultMarkdownParser.tokens,
  softbreak: { node: 'hard_break' },
});

export function parseCaptureMarkdown(source) {
  const doc = parser.parse(source);
  let hasImage = false;
  doc.descendants((node) => { if (node.type === nodes.image) hasImage = true; });
  return hasImage ? null : doc;
}

export function serializeCaptureMarkdown(doc) {
  return defaultMarkdownSerializer.serialize(doc);
}

function ancestor({ selection }, type) {
  const { $from, $to } = selection;
  for (let depth = $from.sharedDepth($to.pos); depth > 0; depth--) {
    if ($from.node(depth).type === type) return $from.before(depth);
  }
  return null;
}

function listCommand(type, other) {
  return (state, dispatch) => {
    if (ancestor(state, type) !== null) return liftListItem(nodes.list_item)(state, dispatch);
    const alternate = ancestor(state, other);
    const attrs = type === nodes.bullet_list ? { bullet: '-', tight: true } : { order: 1, tight: true };
    if (alternate === null) return wrapInList(type, attrs)(state, dispatch);
    dispatch?.(state.tr.setNodeMarkup(alternate, type, attrs));
    return true;
  };
}

const commands = {
  bold: toggleMark(marks.strong),
  italic: toggleMark(marks.em),
  heading: (state, dispatch) => (state.selection.$from.parent.type === nodes.heading
    ? setBlockType(nodes.paragraph) : setBlockType(nodes.heading, { level: 2 }))(state, dispatch),
  bullets: listCommand(nodes.bullet_list, nodes.ordered_list),
  numbers: listCommand(nodes.ordered_list, nodes.bullet_list),
  quote: (state, dispatch) => (ancestor(state, nodes.blockquote) === null
    ? wrapIn(nodes.blockquote) : lift)(state, dispatch),
};

function formatCommand(name) {
  return (state, dispatch) => commands[name](state, dispatch && ((tr) => dispatch(closeHistory(tr))));
}

function activeFormats(state) {
  const { selection, storedMarks, doc } = state;
  const { $from, from, to } = selection;
  const hasMark = (type) => selection.empty
    ? Boolean(type.isInSet(storedMarks || $from.marks()))
    : doc.rangeHasMark(from, to, type);
  return {
    bold: hasMark(marks.strong),
    italic: hasMark(marks.em),
    heading: $from.parent.type === nodes.heading,
    bullets: ancestor(state, nodes.bullet_list) !== null,
    numbers: ancestor(state, nodes.ordered_list) !== null,
    quote: ancestor(state, nodes.blockquote) !== null,
  };
}

export function createCaptureEditor(mount, doc, { change, maxLength, editable }) {
  const softBreak = (state, dispatch) => {
    if (state.selection.$from.parent.type === nodes.code_block) return false;
    dispatch?.(state.tr.replaceSelectionWith(nodes.hard_break.create()).scrollIntoView());
    return true;
  };
  const state = EditorState.create({
    doc,
    plugins: [
      history(),
      keymap({
        'Mod-b': formatCommand('bold'), 'Mod-i': formatCommand('italic'),
        'Mod-z': undo, 'Mod-Shift-z': redo, 'Mod-y': redo,
        Enter: chainCommands(splitListItem(nodes.list_item), baseKeymap.Enter),
        'Shift-Enter': softBreak,
      }),
      keymap(baseKeymap),
    ],
  });
  const view = new EditorView({ mount }, {
    state,
    editable,
    handleDOMEvents: {
      paste(editor, event) {
        const data = event.clipboardData;
        // The journal's attachment handler owns image uploads.
        event.preventDefault();
        if ([...(data?.files || [])].some((file) => file.type.startsWith('image/'))) return true;
        const text = data?.getData('text/plain');
        if (text) editor.pasteText(text, event);
        return true;
      },
      drop(_editor, event) {
        // The desktop bridge handles external drops as text.
        event.preventDefault();
        return true;
      },
    },
    dispatchTransaction(transaction) {
      const content = transaction.docChanged ? serializeCaptureMarkdown(transaction.doc) : undefined;
      if (content !== undefined && content.length > maxLength) {
        view.updateState(view.state);
        return;
      }
      view.updateState(view.state.apply(transaction));
      change(content);
    },
  });
  return {
    focus: () => view.focus(),
    destroy: () => view.destroy(),
    updateEditable: () => view.setProps({ editable }),
    activeFormats: () => activeFormats(view.state),
    format(name) {
      view.focus();
      if (!view.composing) formatCommand(name)(view.state, view.dispatch);
    },
    insertText(text, append) {
      if (append) view.dispatch(view.state.tr.setSelection(Selection.atEnd(view.state.doc)));
      view.focus();
      return view.pasteText(text);
    },
  };
}