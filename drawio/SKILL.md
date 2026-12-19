---
name: drawio
description: "Use for creating, editing or exporting draw.io diagrams, .drawio files, flowcharts, architecture, ER, sequence, class and network diagrams, mockups, wireframes and UI sketches. Includes drawio, drawoi, PNG, SVG, PDF and diagram URLs. In inline-capable chats with the draw.io MCP create_diagram tool, prefer that tool unless the user requests a file, export or URL."
---

# Draw.io diagrams

Create an editable diagram in the user's language. **Always keep the `.drawio` source**, including after export or URL generation. Preserve existing sources when making variants.

If the user wants an inline diagram and the chat renders `create_diagram` results, use that tool. When the tool would only return a link (including CLI sessions), use the file workflow below. Honor explicit requests for a local file, export or link.

## Choose the authoring path

Use the local references for the task at hand. Upstream links are optional fallbacks.

| Input or goal | Workflow |
| --- | --- |
| Standard flowchart, sequence, class, state, ER, timeline or similar diagram | Prefer [Mermaid](references/mermaid.md). Convert the `.mmd` into editable cells before exporting. |
| Precise geometry, custom icons, swimlanes, existing files or offline creation | Write or edit [native XML](references/xml.md). Repair newly authored XML and validate before delivery. |
| Spreadsheet rows, org charts or dependency lists | Use [CSV import](references/csv.md) or map rows directly to XML when a local artifact is needed. |
| Dense graphs, routing, colors or publication figures | Use the [layout and style guide](references/layout.md) for grids, ELK, edge routing and preview checks. |

Use a descriptive lowercase base name such as `login-flow`. The default deliverable is `login-flow.drawio`. Add `.png`, `.svg` or `.pdf` to that filename for exports with embedded XML.

## Prepare and check the source

Examples use paths relative to this skill folder. From another working directory, point `scripts/` at the installed skill and use the project's paths for artifacts. Quote paths containing spaces. The helpers use Node.js 18+ with no package installation.

```text
node scripts/drawio-utils.mjs find
node scripts/drawio-utils.mjs repair login-flow.drawio
node scripts/drawio-utils.mjs validate login-flow.drawio
```

- `find` prints the Desktop executable. Set `DRAWIO_PATH` for a custom install. See [platform discovery and troubleshooting](references/platforms.md) for Windows, WSL, macOS and Linux.
- `repair` updates the file in place only after the repaired model passes the local checks. Use `validate` alone for a read-only check of an existing file. Fix reported errors before layout, export or URL generation.
- For a named icon, look up its exact style with `node scripts/find-shapes.js "aws4 lambda" "github"` (network required). On Node.js 24.14+ or another runtime with `http.setGlobalProxyFromEnv`, lookup honors `HTTPS_PROXY`, falls back to `HTTP_PROXY` and respects `NO_PROXY`. Use labeled generic shapes if lookup is unavailable. Avoid guessing library names.

## Convert and export

On **Windows PowerShell 5.1**, use [drawio.ps1](scripts/drawio.ps1) for **every** Desktop operation, including layout and preview. It locates the executable, quotes arguments and runs `Start-Process -Wait -NoNewWindow`. Direct invocation of the GUI executable can return before output is ready.

If PowerShell disables local scripts, see the [process-scoped invocation](references/platforms.md#windows-powershell-51). Pass each argument separately so filenames with spaces reach Desktop intact.

```powershell
# Only for Mermaid input
.\scripts\drawio.ps1 -Arguments @('-x','-f','xml','-o','login-flow.drawio','login-flow.mmd')
node scripts/drawio-utils.mjs validate login-flow.drawio
if ($LASTEXITCODE -ne 0) { throw 'Check the diagram source' }

# For either input, after validation
.\scripts\drawio.ps1 -Arguments @('-x','-f','png','-e','-b','10','-o','login-flow.drawio.png','login-flow.drawio')
Get-Item -LiteralPath .\login-flow.drawio.png | Select-Object FullName, Length
```

On **native macOS or Linux**, use the executable returned by `find` in place of `drawio` if needed. For a Windows executable under WSL, use the [Windows launcher](references/platforms.md).

```text
drawio -x -f xml -o login-flow.drawio login-flow.mmd
node scripts/drawio-utils.mjs validate login-flow.drawio
drawio -x -f png -e -b 10 -o login-flow.drawio.png login-flow.drawio
```

Run only the steps needed. Stop on failure. For SVG or PDF change both `-f` and the output suffix. Use `-e` to embed the diagram. Exporting directly from Mermaid with `-e` can crash Desktop. Apply optional XML layout before export so the editable source and export match.

Without Desktop, `node scripts/mermaid-to-drawio.js login-flow.mmd` uses an installed Chromium browser and downloads converter scripts. If that fails, author XML locally. Deliver the source and explain any missing export. Desktop is required for the CLI export and layout steps.

## Browser links

Generate links locally without Desktop. The `#R` fragment contains the diagram, so share it only with the intended audience. For Windows and WSL, open a `.url` shortcut to preserve the entire fragment.

```powershell
node scripts/drawio-utils.mjs url login-flow.drawio
node scripts/drawio-utils.mjs shortcut login-flow.drawio login-flow.url
if ($LASTEXITCODE -eq 0) { Start-Process -FilePath .\login-flow.url }
```

The shortcut command creates a new file and refuses to overwrite an existing one. Return the URL and local source path. If a browser truncates a long link, use the local file.

## Verify and deliver

1. Check that each requested file exists, is nonempty and reflects the latest source. Confirm node, label and connector counts against the request.
2. For papers and technical blogs, export a 2× PNG preview and inspect it visually. Fix clipping, overlap, crossing edges, spacing and CJK or math rendering, then render and inspect again. If preview is unavailable, say so.
3. [Open the requested result](references/platforms.md) where supported and give the user the paths to the source and exports. Report any failed conversion or missing visual check.
