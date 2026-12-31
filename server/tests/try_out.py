import sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import test_photos_door as t
for n in range(2):
    for name in ("without", "with"):
        d = Path(tempfile.mkdtemp())
        s = t.google_photos.same_chrome(d)
        if name == "without":
            s = [x for x in s if "browser-signin" not in x]
        print(n, name, *t._signs_out(d, s, 25), flush=True)
