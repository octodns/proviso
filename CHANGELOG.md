## 0.5.0 - 2026-12-16

Minor:
* Read the project's dependencies straight from pyproject.toml when they're declared statically, instead of building the project, on the host and with --docker; --build-project forces the build. - [#85](https://github.com/octodns/proviso/pull/85)
* Cache HTTP requests in the per-user cache directory by default, so later runs only download what's changed. Add --no-cache to cache in memory instead, and remove persistent cache entries unused for 30 days - [#72](https://github.com/octodns/proviso/pull/72)
* Fix dependencies being silently dropped for packages without index metadata, such as sdist-only releases, by reading them from the downloaded file. Running a package's build backend when that isn't enough is opt-in with `--build-sdists`; otherwise proviso reports an error - [#54](https://github.com/octodns/proviso/pull/54)
* Add --pre to include pre-releases for all packages; pre-releases are otherwise only used when a specifier names one, regardless of packaging version - [#35](https://github.com/octodns/proviso/pull/35)
* Add `--docker` to probe each target Python and build the project's metadata in a container from an official `python` image, so the requirements no longer depend on the host's interpreter and platform, and can target a Python the host doesn't have.
* Add --index-url and --extra-index-url, or PROVISO_INDEX_URL and PROVISO_EXTRA_INDEX_URL, to resolve against package indexes other than PyPI; each package comes from the first index that has it. A 401 from an index consults keyring for credentials only with --keyring
* With `--docker`, `--build-sdists` builds each sdist in the target Python's container, so a package whose dependencies vary by Python version resolves correctly for each target.

Patch:
* Keep the user's umask after unpacking an sdist that has an executable file. unearth reset it to 0, so files created afterwards, such as the requirements file, were world-writable (https://github.com/frostming/unearth/pull/205) - [#84](https://github.com/octodns/proviso/pull/84)
* Stop passing the index URL environment variables, which can hold credentials, to sdist builds and the install of their build requirements with --build-sdists - [#82](https://github.com/octodns/proviso/pull/82)
* Stop passing the index URL environment variables, which can hold credentials, to the project's build backend - [#78](https://github.com/octodns/proviso/pull/78)
* Keep package index credentials out of the HTTP cache, log and error messages, and the requirements file header, and don't prompt for them - [#75](https://github.com/octodns/proviso/pull/75)
* Name the base package requirement that conflicts with a requirement with extras instead of saying no version satisfies it - [#67](https://github.com/octodns/proviso/pull/67)
* Fail with a clear error when the project or a dependency uses a direct reference (`name @ url`), which isn't supported, instead of silently resolving it by name from the index - [#63](https://github.com/octodns/proviso/pull/63)
* Use a yanked release when a requirement pins it exactly with == or ===, with a warning, as pip does - [#60](https://github.com/octodns/proviso/pull/60)
* Report resolution, network, and argument errors as a single clear message instead of a traceback, and raise the resolution round limit to match pip - [#59](https://github.com/octodns/proviso/pull/59)
* Treat a target Python version as its whole release series, so a dependency or Requires-Python that needs a later patch release is no longer dropped - [#56](https://github.com/octodns/proviso/pull/56)
* Fix project requirements with environment markers being dropped or evaluated against the Python running proviso instead of each target Python version - [#51](https://github.com/octodns/proviso/pull/51)
* Date a release by its first upload for the dependency cooldown, so files added to it later are still used, and exempt versions the project pins exactly
* Speed up resolution by checking wheel tags against a set of the supported ones and each Requires-Python value once per target Python version
* Expand a project's requirements on its own extras, such as `mypkg[test]`, from the local metadata instead of resolving the project from PyPI
* Speed up resolving for several target Python versions by parsing each index page, and reading each file's index metadata, once per run instead of once per version

## 0.4.0 - 2026-11-11

Minor:
* Support unearth 0.19, which switched from httpx to httpx2; proviso now uses httpx2 and hishel's httpx2 integration. - [#32](https://github.com/octodns/proviso/pull/32)
* Support hishel 2.x, which is now required. Existing hishel 1.x cache databases are cleared automatically, and caching without --cache-db is now in-memory as documented. - [#30](https://github.com/octodns/proviso/pull/30)
* Default --cooldown-days to 7 so dependency cooldown is on by default; pass 0 to disable - [#27](https://github.com/octodns/proviso/pull/27)
* Modernize packaging: move build metadata from setup.py into pyproject.toml, remove setup.py; require Python >=3.10 - [#24](https://github.com/octodns/proviso/pull/24)
* Mirror pip's resolution provider for performance and correctness - [#23](https://github.com/octodns/proviso/pull/23)
* Cache find_matches results per package to avoid combinatorial blowup when many packages share a common dependency - [#22](https://github.com/octodns/proviso/pull/22)

Patch:
* Resolve extras on dependency requirements, e.g. `hishel[httpx]` now pulls in the `httpx` extra's dependencies - [#31](https://github.com/octodns/proviso/pull/31)
* resolver: increase max_rounds to 1000 to support large package graphs - [#20](https://github.com/octodns/proviso/pull/20)

## 0.3.0 - 2026-04-03

Minor:
* Use CachingClient as a context manager to ensure proper resource cleanup. - [#13](https://github.com/octodns/proviso/pull/13)

Patch:
* Correctly resolve optional dependencies when extras are requested. - [#11](https://github.com/octodns/proviso/pull/11)
* Raise exception on HTTP errors when fetching package metadata. - [#12](https://github.com/octodns/proviso/pull/12)

## 0.2.0 - 2025-11-28

Minor:
* Minor bump to see if there's further pypi collisions

## 0.1.0 - 2025-11-26

Minor:
* Add --cooldown-days option for dependency cooldowns - [#7](https://github.com/octodns/proviso/pull/7)
* Add x-python-version-not-supported marker to requirements files - [#5](https://github.com/octodns/proviso/pull/5)
* Move to hishel http caching, more configurable - [#4](https://github.com/octodns/proviso/pull/4)

Patch:
* Support building packages with no extras - [#3](https://github.com/octodns/proviso/pull/3)

## 0.0.1 - 2025-11-16

- Initial release
