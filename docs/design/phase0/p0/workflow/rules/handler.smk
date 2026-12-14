import json, time
from pathlib import Path
onstart:
    Path(".p0_onstart_included").write_text(json.dumps({"t": time.time()}))
