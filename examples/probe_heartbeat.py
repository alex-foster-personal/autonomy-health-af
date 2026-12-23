"""Example probe: report whether a heartbeat file exists and when it last changed.

Your task touches the file whenever it makes progress. To mark the task as
paused or completed, write that word into the file. Touching the file does not
clear the word, so empty the file when the task resumes.
"""

import json
import os
import sys

path = sys.argv[1]
try:
    with open(path) as stream:
        word = stream.read().strip()
    modified = os.stat(path).st_mtime
except OSError:
    print(json.dumps({"ok": False}))
else:
    state = word if word in ("paused", "completed") else "active"
    print(json.dumps({"ok": True, "last_progress_at": modified, "state": state}))
