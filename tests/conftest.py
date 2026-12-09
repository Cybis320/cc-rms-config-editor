import os
import tempfile

# Keep unit tests out of the real change journal.
os.environ.setdefault("CONFIG_EDITOR_JOURNAL", os.path.join(tempfile.mkdtemp(prefix="cfg-test-"), "changes.log"))

# ... and out of the real measurement cache (the storage checks read the disks' other data from it)
os.environ.setdefault("CONFIG_EDITOR_MEASURED", os.path.join(tempfile.mkdtemp(prefix="cfg-test-"), "measured.json"))
