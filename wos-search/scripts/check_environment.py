"""Read-only checks and relocatable MCP configuration. No installs or config edits."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

def executable(name):
    path=shutil.which(name)
    if not path:return dict(found=False)
    try:
        result=subprocess.run([path,'--version'],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=10,
                              **({'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {}))
        return dict(found=True,path=path,version=(result.stdout or result.stderr).strip().splitlines()[0])
    except (OSError,subprocess.TimeoutExpired,IndexError):return dict(found=True,path=path,version='unknown')

def inspect(root=None):
    root=Path(root).resolve() if root else Path(__file__).resolve().parents[1]
    connector=root/'assets/wos-mcp';uv=shutil.which('uv') or 'uv'
    args=['--directory',str(connector),'run','--locked','wos-mcp']
    chrome=[]
    for p in [Path(os.environ.get('PROGRAMFILES',''))/'Google/Chrome/Application/chrome.exe',
              Path(os.environ.get('LOCALAPPDATA',''))/'Google/Chrome/Application/chrome.exe',
              Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')]:
        if p.is_file():chrome.append(str(p))
    linux=shutil.which('google-chrome') or shutil.which('chromium')
    if linux:chrome.append(linux)
    toml='[mcp_servers.wos-search]\ncommand = '+json.dumps(uv)+'\nargs = '+json.dumps(args,ensure_ascii=False)+'\nstartup_timeout_sec = 60\ntool_timeout_sec = 120\n'
    return dict(python=dict(path=sys.executable,version=sys.version.split()[0],supported=sys.version_info>=(3,12)),
                tools={name:executable(name) for name in ('uv','node','npm','npx','codex')},chrome_candidates=chrome,
                connector=str(connector),connector_complete=all((connector/p).is_file() for p in ('pyproject.toml','uv.lock','src/wos_mcp/server.py')),
                suggested_mcp_toml=toml,note='Read-only; does not verify Chrome login, WoS subscription or tool availability in this session.')

if __name__=='__main__':print(json.dumps(inspect(),ensure_ascii=False,indent=2))
