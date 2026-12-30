"""Create a clean relocatable zip without environments, browser data or caches."""
import argparse
import hashlib
from pathlib import Path
import zipfile

EXCLUDED={'.git','.venv','__pycache__','.pytest_cache','.ruff_cache','.browser-tools','node_modules','dist','build'}

def package(output):
    here=Path(__file__).resolve()
    root=here.parents[3] if (here.parents[3]/'skill-bundle.toml').is_file() else here.parents[1]
    output=Path(output).resolve()
    if output.is_relative_to(root):raise ValueError('archive output must be outside the skill')
    if output.exists():raise ValueError('output exists; choose a new filename')
    output.parent.mkdir(parents=True,exist_ok=True)
    files=[]
    for p in sorted(root.rglob('*')):
        relative=p.relative_to(root)
        if any(part in EXCLUDED or part.endswith('.egg-info') for part in relative.parts):continue
        if not p.is_file() or p.is_symlink():continue
        if p.name.startswith('.env') or p.suffix in ('.pyc','.log') or p.name=='config.toml':continue
        files.append(p)
    with zipfile.ZipFile(output,'w',compression=zipfile.ZIP_DEFLATED) as z:
        for p in files:z.write(p,root.name+'/'+p.relative_to(root).as_posix())
    with zipfile.ZipFile(output) as z:
        if z.testzip() is not None:raise ValueError('zip integrity error')
        for p in files:
            name=root.name+'/'+p.relative_to(root).as_posix()
            if hashlib.sha256(z.read(name)).digest()!=hashlib.sha256(p.read_bytes()).digest():raise ValueError('zip payload mismatch')
    print(f'{output}: {len(files)} files, {output.stat().st_size} bytes')
    return output

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();package(args.output)
