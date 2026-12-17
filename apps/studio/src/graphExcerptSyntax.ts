const tableStart = /^\s*\|[^\r\n]*\r?\n\s*\|[\s:|-]+\|/;
const tableRow = /^ {0,3}\|[^\r\n]+\|[ \t]*$/;

export const isGraphTable = (text: string) => tableStart.test(text);

export function hasGraphMarkdown(text: string) {
  return tableRow.test(text) || /[\r\n]|^\s*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+|>\s)|<\/?[a-z][^>]*>|\*\*|__|`|\]\(/i.test(text);
}

export const isTableRow = (text: string) => tableRow.test(text);
