"""Atomic primary receipts with a separate-drive recovery journal on I/O failure."""
import json,time
import logging
from pathlib import Path
from render_gc import after_failure

def save(job,path,recovery):
    path,recovery=Path(path),Path(recovery)
    fallback=recovery/path.name
    temporary=path.with_suffix('.json.tmp')
    job['persistence']={'active':'primary'}
    try:
        temporary.write_text(json.dumps(job,ensure_ascii=False,indent=2),encoding='utf8')
        temporary.replace(path)
    except OSError as error:
        recovery.mkdir(parents=True,exist_ok=True)
        job['persistence']={'active':'recovery','primary_errno':error.errno,'recorded_at':time.time()}
        target=fallback.with_suffix('.json.tmp')
        target.write_text(json.dumps(job,ensure_ascii=False,indent=2),encoding='utf8');target.replace(fallback)
        return False
    fallback.unlink(missing_ok=True)
    try:
        after_failure(job, path, recovery)
    except Exception as exc:
        # Housekeeping cannot turn a durable receipt into a failed write.
        logging.getLogger("digital-human.storage").warning("Scratch recovery deferred (%s)", type(exc).__name__)
    return True
