"""Initialize mounted volume ownership, then drop privileges before serving."""
import os
from pathlib import Path
if os.geteuid()==0:
    directory=Path('/app/data'); directory.mkdir(parents=True,exist_ok=True)
    os.chown(directory,10001,10001)
    for filename in ('careerbridge.sqlite3','careerbridge.sqlite3-wal','careerbridge.sqlite3-shm'):
        file=directory/filename
        if file.exists() and not file.is_symlink(): os.chown(file,10001,10001)
    os.setgroups([]); os.setgid(10001); os.setuid(10001)
os.execvp('python',['python','app.py'])
