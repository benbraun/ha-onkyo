# Development

Use Python 3.14 and uv. From the repository root, run the same checks as CI.

```sh
uv venv --python 3.14
uv pip install -r requirements-dev.txt
script/check
```

The suite uses simulated receiver traffic. Include a regression test for new models, protocol responses or playback behavior. Remove identifiers and personal metadata from fixtures. For changes to strings.json run `.venv/bin/python script/translations.py` and commit the generated English translation.

## Library updates

Make protocol changes in [benbraun/aioonkyo](https://github.com/benbraun/aioonkyo) and run the library tests there. Import an exact published commit into a clean staging directory with `git archive <commit>:src aioonkyo` and include the root LICENCE from that commit in the extracted package. Compare the extracted tree with `custom_components/onkyo/_vendor/aioonkyo` and replace the latter as a unit. Keep imports relative so Home Assistant's global Python dependencies stay untouched.

Update NOTICE, the README link and the pin in script/check_package.py. Verify the file hashes against the independent export before updating VENDOR_HASH. The digest is SHA-256 over the sorted per-file SHA-256 lines with paths relative to the package, including the leading `./`. Run script/check again.

## Release checks

Keep the version in pyproject.toml and manifest.json in sync. Review the minimum Home Assistant version in hacs.json against requirements-dev.txt. Verify the test suite, Hassfest and HACS on the release commit. The Core domain warning is intentional for this custom repository. Do not submit it to the default HACS catalog.

Create a GitHub release tagged with the manifest version. Attach the manual installation archive built with `git archive --format=zip -o onkyo.zip HEAD:custom_components onkyo`. HACS reads the tagged source tree.
