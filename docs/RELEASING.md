# Releasing a new version

For maintainers. The version number lives in one place, the file `VERSION`. The Python package and the installer read it from there, and it is copied to the server with the code. The release badge in the README shows the latest GitHub release.

## Which number

- `0.x.0`: something new, or a change after which the user has to do something.
- `0.x.y`: fixes only, nothing to do after the upgrade.
- `1.0.0`: when new installs and upgrades have been checked on clean servers for several releases, and tool names, token rights and settings are not expected to change.

## Steps

1. In a branch, write the new number to `VERSION`.
2. In `CHANGELOG.md` rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD`, put an empty `## [Unreleased]` above it, and update the links at the bottom. If the user has to do something, say what, with the command.
3. If upgrading needs a special step, add it to `docs/upgrading.md`.
4. Run the checks. All must pass:

   ```bash
   python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
   .venv/bin/python -m pytest -q
   python3 scripts/check_env_sync.py --include-bash
   bash scripts/sanitize-check.sh
   ```

5. On a clean server: a new install, and an upgrade from the previous release that starts with `scripts/backup.sh` as in `docs/upgrading.md`. Put that copy back once with its `restore.sh`. After each, `cat /opt/gbrain/VERSION` shows the new number and `cd /opt/gbrain && sudo -u gbrain bash scripts/smoke-test.sh` passes.
6. Merge the pull request into `main`.
7. Tag the merged commit and publish the release with the text of this version from `CHANGELOG.md`:

   ```bash
   git switch main && git pull
   version="$(cat VERSION)"
   awk -v v="[$version]" '/^## /{on=($2==v); next} /^\[.*\]: /{on=0} on' CHANGELOG.md \
     | sed "s#](docs/#](https://github.com/qwwiwi/public-gbrain-agentos/blob/v$version/docs/#g" > /tmp/notes.md
   git tag -a "v$version" -m "gbrain $version"
   git push origin "v$version"
   gh release create "v$version" --title "gbrain $version" --notes-file /tmp/notes.md
   ```

8. Open the README on GitHub: the release badge shows the new number within a few minutes.

A published tag is never moved. A mistake in a release is fixed by the next one.
