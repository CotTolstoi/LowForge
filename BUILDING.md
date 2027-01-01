# Building LowForge

The product version is defined in `router/__init__.py` and repeated in
`pyproject.toml`. To install and run LowForge, see [README.md](README.md).

## Releases

Pushing a tag that starts with `v` runs `.github/workflows/release.yml`. The
workflow archives the tagged source, adds a SHA-256 file, and publishes a GitHub
release. The release notes come from the matching section in `CHANGELOG.md`.

Before you tag a release:

1. Update the version in `router/__init__.py`, `pyproject.toml`,
   `REPL_SETUP.md`, and the tests that check it.
2. Add a section for the version to `CHANGELOG.md`.
3. Run the full offline test suite in one process, `python -m pytest`. It must
   pass without failures or warnings. While you work,
   `python tools/dev/run_tests.py -j 4` is quicker: it runs every test file in a
   process of its own, four at a time.

## Windows source package

`tools/dev/build_beta.py` builds a smaller ZIP for running the web interface on
Windows. Run it from a clean, committed checkout:

```powershell
python tools/dev/build_beta.py --output ../releases
```

The ZIP contains the committed application files, a Windows launcher, short
instructions, and `BUILD-MANIFEST.json`, which records the source commit, the
version, and the SHA-256 of each file. File order, timestamps, and permissions
are fixed, so the same source and the same Python and zlib versions produce the
same archive. The script does not replace an existing archive. Tests, provider
settings, runtime data, and benchmark results are not included.

To update an installed package, extract the new one into a new folder and copy
`.router-data` into it before the first launch. `START.bat` clears
`router\__pycache__` so that old bytecode is not loaded. If you extract over an
existing folder and start `python main.py` directly, delete that cache first.

To check a package, build it twice into separate folders and compare the SHA-256
values. Then extract it into a new folder, check the hashes in the manifest, and
run `python main.py --help`. This does not replace testing the application.
