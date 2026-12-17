## Proviso requirements.txt management

A tool for managing requirements.txt version pinning and updating. Proviso extracts dependencies from your project's setup.py or pyproject.toml, resolves all transitive dependencies using PyPI or the package indexes you choose, and generates a fully pinned requirements.txt file that works across multiple Python versions.

### Installation

#### Command line

```
pip install proviso
```

#### requirements.txt/setup.py

Pinning specific versions or SHAs is recommended to avoid unplanned upgrades.

##### Versions

```
# Start with the latest versions and don't just copy what's here
proviso==0.0.1
```

##### SHAs

```
# Start with the latest/specific versions and don't just copy what's here
-e git+https://git@github.com/octodns/proviso.git@ec9661f8b335241ae4746eea467a8509205e6a30#egg=proviso
```

### Usage

#### Basic usage

Generate a requirements.txt for all currently active Python versions:

```bash
proviso
```

This will:
1. Read dependencies from your project's setup.py or pyproject.toml
2. Resolve all transitive dependencies from PyPI, or the [package indexes](#package-indexes) you choose
3. Generate a requirements.txt with pinned versions that work across all currently active Python versions (queried from endoflife.date)

#### Common options

Generate requirements for specific Python versions:

```bash
proviso --python-versions 3.10,3.11,3.12
```

Each version stands for a series of Python releases. `3.12` covers every 3.12
release, `3` covers every 3.x release, and `3.12.5` covers only that release.
A dependency is pinned when any release in the series needs it, for example
because of a `python_full_version` marker or a `Requires-Python` that needs a
later patch release. Targets must not overlap, so `3.12` can't be combined
with `3.12.5` or `3`. Use `3.12` and `3.13`, or `3.12.4` and `3.12.5`.

proviso doesn't check your project's own `Requires-Python` against the
targets, with or without `--docker`. A target that your project doesn't
support still gets resolved.

Include specific extras (e.g., dev dependencies):

```bash
proviso --extras dev,test
```

Specify a custom output file:

```bash
proviso --filename requirements-dev.txt
```

Customize the header comment:

```bash
proviso --header "# Generated requirements - do not edit"
```

By default proviso ignores anything published in the last 7 days, so a
brand-new release doesn't get pinned the moment it lands. A release is dated
by its first upload, so a file added to an older release later, such as a
wheel for a new Python, is still used. A version that your project pins
exactly with `==` or `===` is used even if it's newer; pins in dependencies
aren't exempt. An index that only serves the HTML "simple" API, not the JSON
API, gives no upload times, so its releases can't be dated and are all
excluded; proviso warns when this happens. Adjust the window:

```bash
proviso --cooldown-days 14
```

Or turn it off entirely to always take the newest releases:

```bash
proviso --cooldown-days 0
```

Pre-releases are skipped unless a requirement's specifier names one, such as
`foo>=2.0b1`. To consider pre-releases for every package:

```bash
proviso --pre
```

#### Project metadata

When your `pyproject.toml` declares the project's dependencies statically in
its `[project]` table, proviso reads them from there and doesn't build the
project, so none of the project's code runs. Build backends must use static
`[project]` values, so for the backends that follow the spec the output is
the same as from a build; the cases below where a backend can change them
are built. The version can still be dynamic, since proviso doesn't use it.

proviso builds the project's metadata with its build backend instead when
any of these is true:

- There's no `pyproject.toml`, or it has no `[project]` table.
- `name`, `dependencies`, or `optional-dependencies` is listed in `dynamic`.
- `dependencies` or `optional-dependencies` is missing and the project has a
  `setup.py` or `setup.cfg`. Some older setuptools releases fill a missing
  key from those files.
- A dependency or optional dependency contains a `{`. hatchling replaces
  `{...}` context fields, such as `{root:uri}`, and pdm-backend expands
  `${VAR}` environment variables in them.
- `[tool.poetry.dependencies]` lists anything other than `python`, or
  `[tool.poetry.extras]` isn't empty. poetry-core 2 takes the dependencies and
  extras from there when `[project]` doesn't declare them.
- `pyproject.toml` isn't valid, for example an invalid project name, a
  malformed requirement, an invalid extra name, or a missing version. The build reports the error.

Run with `--level DEBUG` to see why proviso builds the project. To always
build it, pass `--build-project`:

```bash
proviso --build-project
```

Use `--build-project` with a build backend that doesn't follow `[project]`,
such as setuptools before 61, or one that changes its dependencies in a way
proviso doesn't detect. With such a backend, proviso would read `[project]`
while the build uses other values.

#### Package indexes

proviso resolves against PyPI by default. To use another package index, such
as a private one or a mirror, give its URL with `--index-url`. To add indexes
that are searched before it, give `--extra-index-url` once for each:

```bash
proviso --index-url https://mirror.example.com/simple/ \
  --extra-index-url https://private.example.com/simple/
```

The `PROVISO_INDEX_URL` and `PROVISO_EXTRA_INDEX_URL` environment variables do
the same. `PROVISO_EXTRA_INDEX_URL` takes a list of URLs separated by
whitespace. Each option on the command line overrides its own environment
variable. An empty `--extra-index-url ''` is ignored, so it overrides
`PROVISO_EXTRA_INDEX_URL` with no extra indexes.

proviso searches the extra indexes in the order given, then the
`--index-url` index. Each package comes from the first index that lists any
files for it, even if they're all too new, yanked, or not compatible with the
target Python. An index that doesn't have the package, because it returns a
404 or an empty page, is skipped. proviso doesn't consult the later indexes for
that package, so a private package can't be replaced by a public package with
the same name and a higher version (dependency confusion). An index that fails
for another reason, such as a 401 or a 500, isn't skipped: the package has no
files and proviso fails to resolve it. Some private registries return a 404
rather than a 401 or 403 when credentials are missing or expired, so proviso
moves on to the next index. If a private package resolves from a public index,
check the credentials.

Index URLs must use HTTPS. Plain HTTP is only accepted for `localhost`,
`127.0.0.0/8`, and `::1`.

To authenticate, put the credentials in the URL, such as
`https://user:token@private.example.com/simple/`, or in `~/.netrc`. Any `/`,
`?`, `#`, `@`, or whitespace in the credentials must be percent-encoded, such as
`/` as `%2F`. Prefer the environment variables to the command line for a URL
with a token, so the token doesn't show up in your shell history or process
list. In this example `TOKEN` must already be percent-encoded:

```bash
export PROVISO_EXTRA_INDEX_URL=https://__token__:${TOKEN}@private.example.com/simple/
proviso
```

proviso never writes credentials to the HTTP cache, its log messages, or the
requirements file. On a 401 it fails rather than prompting for them. It doesn't
use keyring unless you give `--keyring`. Then, and only after a 401, it looks
for credentials with the Python `keyring` package or the `keyring` command, for
example for the keyring backends of Google Artifact Registry or Azure
Artifacts. Off by default because a keyring backend may prompt or block.

The dependency cooldown needs upload times, which an index that only serves the
HTML "simple" API doesn't give. See the cooldown description under
[Common options](#common-options).

The requirements file doesn't record the indexes, so install it with the same
index configuration. Note that pip's `--extra-index-url` takes the best version
across all indexes, while proviso pinned each package against the first index
that has it. The pins keep pip to the same versions, but pip can still install
a file of the same version from another index.

#### Platform-specific output

proviso resolves for each target Python version, but only for the platform it
runs on. The operating system, CPU architecture, and Python implementation come
from the machine running proviso, as does the glibc or macOS version, so the
same project can produce a different file on Linux, macOS, and Windows, or on
two Linux machines with different glibc versions:

- A dependency behind a marker for another platform, such as
  `colorama; sys_platform == "win32"`, isn't pinned.
- A dependency that only the generating platform needs is pinned without a
  platform marker.
- A release counts as available when it has a wheel for the generating
  platform or an sdist, so on another platform a package can resolve to a
  different version, need `--build-sdists`, or fail to resolve.

Generate the file on the platform you install on, or use
[`--docker`](#running-target-pythons-in-containers) to resolve for the official
`python` images' Linux and glibc instead of the host's. See
[#39](https://github.com/octodns/proviso/issues/39).

#### Running target Pythons in containers

By default proviso gets your project's metadata on the host and resolves for
the host's platform and interpreter. With `--docker`, each target Python runs
in its own container instead:

```bash
proviso --docker --python-versions 3.12,3.13
```

For each target Python version, proviso pulls the image and runs two
containers:

- A probe that reports the interpreter's full version, its environment marker
  values, and the wheel tags it supports. It runs without network access.
- A build of your project's metadata under that interpreter, so a `setup.py`
  that checks the Python version reports that Python's dependencies.

When proviso can read your project's
[metadata statically](#project-metadata) from `pyproject.toml`, it skips the
build: each image is only pulled and probed, and every target uses the same
metadata. Nothing from your project directory is copied into a container, so
the warning and error about files the container's user can't read don't
apply, and none of your project's code runs. Because no target reports its
own version, proviso doesn't log when the project's version differs by
Python. Pass `--build-project` to build it in each container anyway.

The targets' containers are prepared in parallel, up to 8 at a time.

With [`--build-sdists`](#packages-without-index-metadata), proviso also
builds sdists in each target Python's container. See
[Building sdists in containers](#building-sdists-in-containers).

Resolution, package index access, credentials, and the HTTP cache stay on the
host. Each target resolves its own dependencies with its own marker values and
wheel tags. `--extras` accepts an extra that any target provides, and the
project's name must be the same for every target.

The output then describes the image's Linux, CPU architecture, and glibc,
not the host's. The probe reports the platform values, such as
`platform_release`, from the container, which shares the host's kernel.

##### Container engine

`--docker` needs docker or podman. proviso uses the first of `docker` and
`podman` that is on your `PATH` and answers `docker version` or
`podman version`. Docker can be installed while its daemon is out of reach,
and then proviso uses podman. To choose the engine, give its executable:

```bash
proviso --docker --docker-command podman
```

##### Images

The default image is `docker.io/library/python:{version}-slim`. proviso
replaces `{version}` with each target version as you give it, such as `3.12`
or `3.12.4`. If the default image for an `X.Y` target can neither be pulled
nor found locally, proviso tries `X.Y-rc-slim`, for a Python that's only
released as a pre-release so far. Use another image with `--docker-image`,
which must contain `{version}`:

```bash
proviso --docker --docker-image registry.example.com/python:{version}-slim
```

The image must run `python` with pip. The default `-slim` images don't include
git, so a project that takes its version from its repository, such as with
setuptools-scm, needs a `--docker-image` that includes git.

proviso pulls each image before it runs it. If the pull fails but the image is
already present locally, proviso logs a warning and uses the local image. For
an `X.Y` target with the default image, the order is: pull `X.Y-slim`, use a
local `X.Y-slim`, pull `X.Y-rc-slim`, then use a local `X.Y-rc-slim`. proviso
checks that the image's interpreter belongs to the target version. A target
that's a whole major series, such as `3`, isn't accepted with `--docker`.

##### What the build container can access

- Your project directory, mounted read-only. It must be readable by an
  unprivileged user, since the container runs as user and group 65534.
  proviso copies the project tree into memory inside the container and builds
  from the copy. Caches and virtualenvs, such as `.tox` and directories with a
  `pyvenv.cfg`, aren't copied. Files and directories that user can't read,
  such as a mode 0600 editor swap file or `.env`, are left out of the copy too,
  and proviso logs a warning naming them. An unreadable top-level
  `pyproject.toml`, `setup.cfg`, or `setup.py` is an error instead. If the
  build reads one of the files left out, it can fail, or succeed with
  dependencies missing from the output, so make such a file readable by
  others.
- The network, since pip downloads the project's build requirements. The
  container gets no index URLs, credentials, proxy variables, or other values
  from the host's environment, so the build requirements must be available
  from PyPI without a proxy. A private index or a proxy for build
  requirements isn't supported with `--docker` yet. With podman, proviso
  passes `--http-proxy=false` so podman doesn't copy the host's proxy
  variables into the containers. The Docker CLI adds the proxies configured
  under `proxies` in its `~/.docker/config.json` to every container it starts,
  credentials included. proviso doesn't turn that off.
- A writable, in-memory `/tmp` that allows running programs, so build
  requirements such as Cython or ninja work.

On SELinux, proviso disables label separation for the build container rather
than relabel your project directory.

Containers reduce what your project's build code can do to the host, but they
don't remove it: the containers share the host's kernel, and the build
container has network access.

##### Building sdists in containers

With `--docker --build-sdists`, when proviso has to run an sdist's build
backend to learn its dependencies, it runs it in the container of the target
Python it's resolving for:

```bash
proviso --docker --build-sdists --python-versions 3.12,3.13
```

proviso downloads and unpacks the sdist on the host, then builds it in the
same kind of container as your project's metadata, with the same
restrictions:

- The unpacked sdist is mounted read-only. proviso lets other users read the
  unpacked files, inside its private temporary directory only, so the
  container's user can read them.
- The build gets the default network, so pip can download the build
  requirements from PyPI. It gets no index URLs, credentials, proxy
  variables, or other values from the host's environment, see
  [What the build container can access](#what-the-build-container-can-access).
- The package's build code runs under the target Python, not the host's, and
  doesn't run on the host.

Each target Python builds the sdist for itself, and its result is used for
that target only. A package whose dependencies vary by Python version
resolves correctly for each target. Metadata that proviso reads from a file
without building it, such as a wheel's `METADATA`, is still shared by every
target.

##### Generating requirements for a Python the host doesn't have

With `--docker`, the host doesn't need an interpreter for any target. For
example, you can regenerate requirements for a new Python release before you
install it. Install proviso outside the project's virtualenv, such as with
`pipx install proviso` or `uv tool install proviso`, since you can't create
that virtualenv for a Python the host doesn't have.

#### Packages without index metadata

When the index serves no metadata for a package's file, proviso downloads it and
reads the dependencies from the file itself: a wheel's `METADATA`, or an sdist's
`PKG-INFO` when it's reliable (Metadata-Version 2.2 or later with
`Requires-Dist` not `Dynamic`). Neither runs any package code.

Some sdist-only packages can only report their dependencies by running their
build backend. That's off by default, and proviso fails with an error naming the
package and version. To allow it:

```bash
proviso --build-sdists
```

Caveats:

- Building executes the package's build code, so only use `--build-sdists` for
  packages you trust.
- Without `--docker`, the build and the install of its build requirements run
  on the host with your user's access and environment, except that proviso
  withholds `PROVISO_INDEX_URL` and `PROVISO_EXTRA_INDEX_URL`. That doesn't
  hide credentials from code that's determined to find them, because it can
  still read proviso's environment and command line, for example through
  `/proc` on Linux.
- Without `--docker`, the build also runs under the Python running proviso,
  not the target Python, and the result is reused for every target Python
  version. A package whose dependencies vary by Python version may be
  resolved incorrectly (see
  [#53](https://github.com/octodns/proviso/issues/53)). A warning names each
  package that's built this way.
- With `--docker`, each target Python builds the sdist in its own container,
  which doesn't get proviso's environment (see
  [What the build container can access](#what-the-build-container-can-access))
  and resolves #53. See
  [Building sdists in containers](#building-sdists-in-containers).

#### Direct references

proviso resolves every requirement from the package index and doesn't support
direct references such as `foo @ https://example.com/foo-1.0-py3-none-any.whl`.
If the project requires one, whatever its environment marker, proviso fails
with an error that lists each of them. If a dependency requires one for a
target Python, proviso fails with an error that names the requirement and the
package that requires it. Neither writes a requirements file. The error leaves
out the user and password, the query string, and the fragment of a URL, and
shows a URL that can't be parsed as `<unparseable URL>`. A direct reference
to the project itself, such as hatch's `mypkg[test] @ {root:uri}`, is allowed
and handled like any other requirement on the project's own extras: its URL is
ignored and the extras it names are selected.

#### HTTP cache

proviso caches its HTTP requests, such as those to PyPI, in a SQLite database,
so later runs only download what's changed. By default the database is
`http-cache.db` in the per-user cache directory:

- `$XDG_CACHE_HOME/proviso/` when `XDG_CACHE_HOME` is set to an absolute path
- `~/Library/Caches/proviso/` on macOS
- `%LOCALAPPDATA%\proviso\Cache\` on Windows
- `~/.cache/proviso/` otherwise

The cache follows the HTTP caching headers (RFC 9111), so it doesn't hide new
releases: PyPI's index pages are revalidated once they're 10 minutes old. An
entry that hasn't been used for 30 days is removed. Several proviso processes
can share the database at the same time.

Use another database with `--cache-db` or the `PROVISO_CACHE_DB` environment
variable; `--cache-db` takes precedence. To cache in memory for a single run
instead:

```bash
proviso --no-cache
```

`--no-cache` also overrides `PROVISO_CACHE_DB`, and can't be combined with
`--cache-db`. Setting `PROVISO_CACHE_DB` to an empty value turns the persistent
cache off as well. If the default database can't be created or opened, for
example because the home directory is read-only, proviso logs a warning and
caches in memory. A database named with `--cache-db` or `PROVISO_CACHE_DB`
that can't be used is an error.

#### Full command-line reference

```console
usage: proviso [-h] [--directory DIRECTORY] [--extras EXTRAS] [--python-versions PYTHON_VERSIONS] [--filename FILENAME]
               [--level {DEBUG,ERROR,INFO,WARNING,debug,error,info,warning}] [--header HEADER] [--cache-db CACHE_DB |
               --no-cache] [--index-url INDEX_URL] [--extra-index-url EXTRA_INDEX_URL] [--keyring]
               [--cooldown-days COOLDOWN_DAYS] [--pre] [--build-sdists] [--build-project] [--docker]
               [--docker-command DOCKER_COMMAND] [--docker-image DOCKER_IMAGE]

Extract project requirements, resolve dependencies, and manage requirements.txt

options:
  -h, --help            show this help message and exit
  --directory DIRECTORY
                        Project root directory (default: current directory)
  --extras EXTRAS       Comma-separated list of extras to include (e.g., "dev,test"). Defaults to all defined extras.
  --python-versions PYTHON_VERSIONS
                        Comma-separated list of Python versions (e.g., "3.9,3.10,3.11"). Defaults to currently active
                        versions per endoflife.date.
  --filename FILENAME   Output filename or path for requirements (default: requirements.txt). If just a filename, will be
                        placed in --directory; if a path, will be used as-is.
  --level {DEBUG,ERROR,INFO,WARNING,debug,error,info,warning}
                        Logging level (default: WARNING)
  --header HEADER       Header comment to place at the top of the requirements file. Use the string "[command line]" to
                        insert the actual command that was run. (default: "# DO NOT EDIT THIS FILE DIRECTLY - use [command
                        line]")
  --cache-db CACHE_DB   Path to SQLite database for persistent HTTP caching. If not specified, checks the PROVISO_CACHE_DB
                        environment variable. If neither is set, uses http-cache.db in the per-user cache directory, for
                        example ~/.cache/proviso/. An empty value uses in-memory caching.
  --no-cache            Use in-memory HTTP caching for this run instead of a persistent cache, ignoring PROVISO_CACHE_DB.
  --index-url INDEX_URL
                        Base URL of the package index (PEP 503 simple API) to resolve against, searched after any --extra-
                        index-url. If not specified, checks the PROVISO_INDEX_URL environment variable. Default:
                        https://pypi.org/simple/
  --extra-index-url EXTRA_INDEX_URL
                        URL of a package index to search before --index-url. Repeat for several, searched in the order
                        given. If not specified, checks the PROVISO_EXTRA_INDEX_URL environment variable, a whitespace-
                        separated list. An empty value is ignored, so --extra-index-url "" means no extra indexes. Each
                        package comes from the first index that has any files for it.
  --keyring             On a 401 from a package index, look up credentials with the keyring package or command, as pip
                        does. Off by default because a keyring backend may prompt or block.
  --cooldown-days COOLDOWN_DAYS
                        Exclude releases first uploaded within this many days (dependency cooldown). Files added later to
                        an older release are still used, and a version the project pins exactly with == or === is exempt.
                        Default: 7. Use 0 to disable.
  --pre                 Include pre-release versions for all packages. By default, pre-releases are only used for a
                        package whose specifier names one (e.g. "foo>=2.0b1").
  --build-sdists        Allow proviso to run a package's build backend to learn its dependencies when neither the index
                        nor the sdist provides usable metadata. This executes the package's build code. The build runs
                        under the Python running proviso, not the target Python, unless you also pass --docker, which runs
                        it in each target Python's container.
  --build-project       Always build the project's metadata with its build backend, even when pyproject.toml declares its
                        dependencies statically. For build backends that don't follow [project], e.g. setuptools before
                        61. proviso already builds the project when [tool.poetry] declares dependencies or extras.
  --docker              Run each target Python in a container from an official python image, with docker or podman, to
                        learn its marker environment and wheel tags and to build the project's metadata, and any sdists
                        that --build-sdists allows. Resolution, index access and credentials stay on the host. See the
                        README.
  --docker-command DOCKER_COMMAND
                        Container engine executable for --docker. Default: the first of docker and podman that is on the
                        PATH and answers "version".
  --docker-image DOCKER_IMAGE
                        Image for each target Python with --docker, {version} is replaced by the target's version as
                        given. Default: docker.io/library/python:{version}-slim, falling back to its -rc-slim variant for
                        a pre-release Python.
```

#### Features

- **Multi-version support**: Generates a single requirements.txt that works across multiple Python versions, using environment markers (e.g., `package==1.0.0; python_version=='3.10'`) when different versions are needed
- **Complete dependency resolution**: Recursively resolves all transitive dependencies from PyPI or other package indexes
- **Dependency cooldown**: Skips releases published within the last 7 days by default so brand-new releases don't get pinned immediately, configurable with `--cooldown-days` (`0` disables it)
- **Stable releases by default**: Skips pre-releases unless a requirement asks for one or `--pre` is passed
- **Automatic Python version detection**: Uses endoflife.date API to determine currently active Python versions
- **Extras support**: Include optional dependency groups (dev, test, etc.) from your setup.py or pyproject.toml
- **Persistent HTTP cache**: Caches PyPI requests in the per-user cache directory between runs, following HTTP caching headers; `--no-cache` turns it off
- **Static project metadata**: Reads dependencies declared statically in pyproject.toml's `[project]` table without building the project; `--build-project` forces the build
- **Container targets**: With `--docker`, probes each target Python and builds the project's metadata, and any sdists `--build-sdists` allows, in a container from an official `python` image, so the output doesn't depend on the host's interpreter
- **Flexible output**: Generate requirements files with custom names and locations

### Development

See the [/script/](/script/) directory for some tools to help with the development process. They generally follow the [Script to rule them all](https://github.com/github/scripts-to-rule-them-all) pattern. Most useful is `./script/bootstrap` which will create a venv and install both the runtime and development related requirements. It will also hook up a pre-commit hook that covers most of what's run by CI.
