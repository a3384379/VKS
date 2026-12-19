import { mountReading } from "../packages/markdown-runtime/src/readingTools";
// Shared DOM adapter; build embeds it into standalone readers.
import "../packages/markdown-runtime/src/reader.mjs";
import { documentOutline, returnToDocumentTop } from "../packages/markdown-runtime/src/document-reading";

Object.assign(window.VksReaderMarkdown, { documentOutline, returnToDocumentTop, mountReading });

import * as handbook from "../packages/handbook-template/src/reading";
window.VksReaderMarkdown.handbook = handbook;
