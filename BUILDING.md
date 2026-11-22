# Development beta builds

The product version is defined in `router/__init__.py`. The current version
`1.4.0-dev` identifies development of v1.4, not a stable release declaration.
The development checkout is `LowForge-v1.4`; older siblings remain historical.

After committing and reviewing changes, build from a clean checkout:

```powershell
python tools/dev/build_beta.py --output ../releases
```

The builder packages committed application bytes, a Windows launcher, beta
instructions and `BUILD-MANIFEST.json`. It records the exact source commit,
version and SHA-256 of each payload file. Archive ordering, timestamps and
permissions are fixed, so identical sources and Python/zlib toolchains produce
identical archives. It refuses to replace existing archives. Tests, provider
configuration, runtime data and benchmark results are not distributed.

The generated `START.bat` clears only `router\__pycache__` before startup and
stops if that cache cannot be removed. This prevents timestamp/size collisions
from loading stale bytecode after an in-place ZIP overlay. The beta README
recommends updating into a new folder and copying `.router-data` before first
launch; direct `python main.py` after an in-place overlay requires manually
clearing `router\__pycache__` first.

Build twice into separate temporary directories and compare SHA-256 to verify
reproducibility. Extract into a fresh directory, check each manifest hash and
run `python main.py --help` before release. A full runtime/UI check remains a
separate release check. Do not infer test success from archive CRC validation.
