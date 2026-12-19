# Desktop discovery, export and opening

Run `node scripts/drawio-utils.mjs find` first. Success prints one executable path. An explicit `DRAWIO_PATH` overrides discovery, so check or clear a stale override. The Node utility uses exit 1 for runtime errors and 2 for incorrect arguments. See `node scripts/drawio-utils.mjs --help`.

## Windows PowerShell 5.1

[drawio.ps1](../scripts/drawio.ps1) checks `DRAWIO_PATH`, `draw.io.exe` on PATH, Program Files and per-user Programs, the current user and machine uninstall entries (including WOW6432Node), then Program Files on other fixed drives. Use `.\scripts\drawio.ps1 -Find` for the direct PowerShell lookup. A missing PATH entry is common. For a custom install, set the exact executable in the current session.

```powershell
$env:DRAWIO_PATH = '<path-to-draw.io.exe>'
.\scripts\drawio.ps1 -Arguments @('-x','-f','svg','-e','-b','10','-o','Team map.drawio.svg','Team map.drawio')
```

If PowerShell is unavailable or the launcher fails to find Desktop, the Node `find` command checks PATH, Program Files and the current user's local Programs folder directly.

The launcher uses `Start-Process -Wait -NoNewWindow -PassThru`, quotes each argument and checks the exit code. Pass raw paths as individual array items, including paths with spaces. The GUI executable can return control early if invoked directly. Check the resulting file before opening it.

If local script execution is disabled, where permitted run the trusted local helper in a child PowerShell process. This example leaves system settings unchanged. Use `-Command` so PowerShell 5.1 receives the argument array.

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -Command ".\scripts\drawio.ps1 -Arguments @('-x','-f','png','-e','-b','10','-o','map.drawio.png','map.drawio')"
```

## WSL, Linux and macOS

- **WSL** is detected by Microsoft or WSL in the kernel release. The helper converts the script path using `wslpath`, runs the Windows discovery script via `powershell.exe` and translates the result back. If discovery fails, it checks Linux PATH, then Program Files and per-user Programs on mounted drives under `/mnt` in drive-letter order, then the Linux defaults. For Windows Desktop run the launcher in Windows PowerShell with Windows paths. Convert a path with `wslpath -w "/mnt/<drive>/<project>/Team map.drawio"`. Keep the script and diagram on a Windows-accessible drive. Use a Windows-format `DRAWIO_PATH` inside PowerShell.
- **Native Linux** uses `drawio` or `draw.io` on PATH, then the Snap and `/opt/drawio` defaults. Use `xdg-open "Team map.drawio"` to open an associated file or pass the entire quoted URL to `xdg-open`.
- **macOS** tries PATH, system and user Applications, then Spotlight. Use the binary inside `draw.io.app/Contents/MacOS` so Electron can resolve its helpers. Open files or quoted links with `open`.

## Export flags

| Flags | Effect |
| --- | --- |
| `-x -f xml -o OUTPUT INPUT` | Convert Mermaid or apply XML layout |
| `-x -f png -e -b 10` | Export, embed editable XML and add a 10 px border. SVG and PDF also support `-e`. JPEG cannot embed XML. |
| `-t`, `-s 2` | Transparent PNG, or double the scale |
| `--width`, `--height` | Fit a dimension while preserving aspect ratio |
| `-a`, `-p 2` | All pages for PDF, or select the second page |
| `--crop` | Crop PDF to the diagram |
| `--disable-gpu` | Retry a failed Electron GPU launch, especially on remote desktops and VMs |

A missing output can mean an unsupported `.mmd` input or `--layout` option. Check the Desktop version and use explicitly positioned XML if needed. For a blank output, check the first Mermaid keyword, root cells, layer visibility, page selection and edge geometry. CLI success alone does not prove the image rendered correctly.

## Opening files and links

In VS Code, inspect `code --list-extensions` for `hediet.vscode-drawio`. When present, `code "Team map.drawio"` also works for embedded `.drawio.svg` and `.drawio.png` files. Substitute the editor's own command for Cursor or Windsurf. Otherwise use the OS association. For PDF use the system viewer.

On Windows use `Start-Process -FilePath '.\Team map.drawio'` for viewing. For browser links on Windows or WSL, generate a shortcut with `node scripts/drawio-utils.mjs shortcut "Team map.drawio" "Team map.url"` and open its path in Windows PowerShell. Passing the raw URL through a command interpreter can lose the query parameters or diagram fragment. The shortcut contains the full encoded diagram. Keep it with the same care as the source. If opening fails, provide the absolute file path or URL.
