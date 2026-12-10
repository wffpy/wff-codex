# Browser libraries

These pinned browser builds are served by the Gateway so the chat UI does not
depend on a CDN at runtime.

| File | Version | Source | License |
| --- | --- | --- | --- |
| `marked.min.js` | 15.0.12 | npm `marked` | MIT |
| `purify.min.js` | 3.2.5 | npm `dompurify` | Apache-2.0 or MPL-2.0 |
| `xterm/xterm.js`, `xterm/xterm.css` | 6.0.0 | npm `@xterm/xterm` | MIT |
| `xterm/addon-fit.js` | 0.11.0 | npm `@xterm/addon-fit` | MIT |
| `lucide.min.js` | 0.468.0 | npm `lucide` | ISC |

Markdown output is passed through DOMPurify before insertion into the page.
