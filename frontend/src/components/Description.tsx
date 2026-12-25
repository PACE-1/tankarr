import type { ReactNode } from "react";

const DESCRIPTION_INLINE = /\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|\*\*([^*]+)\*\*|\*([^*\n]+)\*|__([^_]+)__|(?:^|(?<=\s))_([^_\n]+)_(?=\s|$)/g;

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let last = 0;
  for (const match of text.matchAll(DESCRIPTION_INLINE)) {
    const index = match.index ?? 0;
    if (index > last) nodes.push(text.slice(last, index));
    const key = `${keyPrefix}-${index}`;
    if (match[1] && match[2]) {
      nodes.push(
        <a key={key} href={match[2]} target="_blank" rel="noreferrer" onClick={(event) => event.stopPropagation()}>
          {match[1]}
        </a>,
      );
    } else if (match[3] || match[5]) {
      nodes.push(<strong key={key}>{match[3] ?? match[5]}</strong>);
    } else {
      nodes.push(<em key={key}>{match[4] ?? match[6]}</em>);
    }
    last = index + match[0].length;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

/**
 * A catalogue's text in the few marks MangaBaka uses: paragraphs, "• " bullets,
 * **bold**, *italic* and [text](https://…) links. Never raw HTML, and no link
 * that is not http(s): the text comes from outside.
 */
export function Description({ text }: { text: string }) {
  return text.split(/\n\s*\n/).map((paragraph, index) => (
    <p key={index} className="series-description-paragraph">
      {paragraph.split("\n").map((line, lineIndex, lines) => (
        <span key={lineIndex}>
          {renderInline(line, `${index}-${lineIndex}`)}
          {lineIndex < lines.length - 1 ? <br /> : null}
        </span>
      ))}
    </p>
  ));
}
