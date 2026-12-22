# Releasing

Pushing a tag such as `v0.2.0` runs `.github/workflows/release.yml`. It builds and tests the
package, then publishes it to PyPI, pushes a container image to
`ghcr.io/agneya-na/openlec`, and creates a GitHub release with the package files and
`OpenLEC.exe`. Nothing is published without a tag. To try only the build and test part, run
the workflow by hand from the Actions tab.

## Once, before the first release

1. Create a [PyPI](https://pypi.org/) account.
2. On PyPI, open *Your account > Publishing* and add a pending GitHub publisher: project
   `openlec`, owner `agneya-na`, repository `OpenLEC`, workflow `release.yml`,
   environment `pypi`. No password or token is stored in GitHub.
3. On GitHub, create the environment `pypi` under *Settings > Environments*. Add yourself as
   a required reviewer there to approve each upload by hand.

## Each release

1. Set `__version__` in `openlec/__init__.py` and merge it to `main`.
2. Tag that commit, in one of two ways:
   - On GitHub, open *Releases > Draft a new release*, type the new tag `v0.2.0`, and publish.
     The workflow then adds the files to that release.
   - From a terminal: `git tag v0.2.0 && git push origin v0.2.0`.
3. Approve the waiting `pypi` step in the workflow's run on the Actions tab.

The workflow stops if the tag and `__version__` differ. A version uploaded to PyPI can never
be uploaded again, so fix a mistake with a new version number. After the first release, make
the container image public under the repository's *Packages*, and shorten the README's install
command to `pip install "openlec[yosys]"`.
