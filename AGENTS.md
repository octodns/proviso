# Developer Agent Guide for proviso

This repository contains the `proviso` utility, a requirements.txt dependency resolution and pinning tool. It extracts dependencies from a project's `setup.py` or `pyproject.toml`, recursively resolves their transitive dependencies using PyPI or other package indexes, and compiles a single, version-pinned `requirements.txt` file containing environment markers that works across multiple Python versions.

> [!IMPORTANT]
> **Core Workflow and Guidelines**
>
> All agents working on this repository must read and follow the general instructions and workflow guidelines defined in the core octoDNS `AGENTS.md` file.
> - **Local check**: Look for the file at `../octodns/AGENTS.md`.
> - **Remote check**: If the local file is not available, fetch it from GitHub: [octoDNS Core AGENTS.md](https://github.com/octodns/octodns/raw/refs/heads/main/AGENTS.md).
>
> You must align your code structure, style, pull request guidelines, and overall development workflows with the instructions specified there.

## Repository & Module Information

### Key Components

- **CLI Entry Point**: [main.py](file:///home/ross/octodns/proviso/proviso/main.py) (function [main](file:///home/ross/octodns/proviso/proviso/main.py#L208-L326)) handles argument parsing, configures logging levels, instantiates the HTTP caching client, fetches Python lifecycle information, calls the resolver, and writes the output requirements file.
- **Metadata Builder**: [Builder](file:///home/ross/octodns/proviso/proviso/builder.py#L10-L33) (defined in [builder.py](file:///home/ross/octodns/proviso/proviso/builder.py)) invokes standard build frontends/backends to compile the project metadata and extract raw dependency definitions. [static_project_metadata](file:///home/ross/octodns/proviso/proviso/builder.py) reads the metadata straight from `pyproject.toml`'s `[project]` table when its name, dependencies and optional-dependencies are static, returning None (logged at DEBUG) whenever the project has to be built; `main.static_metadata` uses it on the host and with `--docker`, where `prepare_target` then skips the in-container build, unless `--build-project` is given.
- **Python Version Manager**: [Python](file:///home/ross/octodns/proviso/proviso/python.py#L13-L52) (defined in [python.py](file:///home/ross/octodns/proviso/proviso/python.py)) queries the `endoflife.date` API to dynamically retrieve currently active Python version cycles.
- **PyPI Dependency Resolver**: [Resolver](file:///home/ross/octodns/proviso/proviso/resolver.py#L25-L232) (defined in [resolver.py](file:///home/ross/octodns/proviso/proviso/resolver.py)) manages PyPI package lookups. It performs recursive dependency resolution, filters packages by release date (implementing dependency cooldown logic), and checks versions using `resolvelib`.
- **Caching HTTP Client**: [CachingClient](file:///home/ross/octodns/proviso/proviso/utils.py#L52-L68) (defined in [utils.py](file:///home/ross/octodns/proviso/proviso/utils.py)) is an HTTP client wrapping `httpx2` and `hishel` to cache PyPI API queries using SQLite, following RFC 9111. `main` uses a persistent database in the per-user cache directory ([default_cache_db_path](file:///home/ross/octodns/proviso/proviso/utils.py)) unless `--cache-db`, `PROVISO_CACHE_DB`, or `--no-cache` says otherwise, and falls back to an in-memory database when the default can't be opened. Tests construct `CachingClient()` without a path, which is in-memory, so they never touch the user cache directory.
- **Container Targets**: [container.py](file:///home/ross/octodns/proviso/proviso/container.py) backs `--docker`. [find_engine](file:///home/ross/octodns/proviso/proviso/container.py) picks docker or podman, and [prepare_target](file:///home/ross/octodns/proviso/proviso/container.py) pulls a target's image, probes its interpreter for a `TargetEnvironment` (marker environment and wheel tags), and builds the project's metadata in a container; `container_targets` in `main` runs it for the targets in a thread pool, up to `MAX_PARALLEL_TARGETS` at a time. Each target's [SdistBuilder](file:///home/ross/octodns/proviso/proviso/container.py) builds sdists in that target's image for `--build-sdists`; `main` passes it to `Resolver.resolve` as `sdist_builder`, whose results the resolver keeps per target, and the resolver makes the unpacked sdist readable by the container's user first (`let_others_read`). Every engine call goes through [run_engine](file:///home/ross/octodns/proviso/proviso/container.py), the one place tests mock. It tracks the live engine processes so that on Ctrl-C [stop_engines](file:///home/ross/octodns/proviso/proviso/container.py) can send each SIGINT, which stops its container, kill any still running after `INTERRUPT_GRACE`, and refuse new ones; tests patch `_processes` with a fresh `_Processes` to reset it. The scripts that run inside the containers, [_container_probe.py](file:///home/ross/octodns/proviso/proviso/_container_probe.py) and [_container_metadata.py](file:///home/ross/octodns/proviso/proviso/_container_metadata.py), are passed as source to `python -I -c`, so they import only the standard library and pip and keep to Python 3.7 syntax.

### Key Workflows & Features

1. **Extraction**: `proviso` reads direct package dependencies and optional extras from `pyproject.toml`'s `[project]` table when they're static (`static_project_metadata`), and otherwise extracts them from `setup.py` or `pyproject.toml` using build APIs. `--build-project` always builds.
2. **Dynamic Active Python Lifecycle Resolution**: If no Python versions are specified, `proviso` contacts `https://endoflife.date/api/python.json` to look up currently supported Python cycles.
3. **Multi-Version Resolution**: For each active Python version, the dependencies are resolved recursively against the package indexes' simple API, PyPI by default. With `--extra-index-url`, each package comes from the first index that lists any files for it, see `SeriesPackageFinder.find_all`.
4. **Environment Markers Generation**: Pinned package versions are combined and written with appropriate PEP 508 environment markers (e.g. `package==1.0.0; python_version=='3.10'`) when different versions are resolved across Python versions.
5. **Dependency Cooldown**: Supports a `--cooldown-days` constraint that excludes packages published newer than the cooldown window.

## Development & Testing

- **Setup Script**: Run `./script/bootstrap` to create a virtual environment, install runtime and development dependencies (including `black`, `isort`, `pyflakes`, and `pytest`), and configure git pre-commit hooks.
- **Test Suite**: Run unit tests using `pytest` via `./script/test` (or `pytest tests/`). Test files are located in [tests/](file:///home/ross/octodns/proviso/tests).
- **Code Coverage**: Verify code coverage using `./script/coverage`.

## Key Constraints & Behaviors

- **Python Version**: Targets Python `>=3.10`, see `requires-python` in `pyproject.toml`.
- **Formatting**: Code formatting is enforced via `black` (version `>=26.0.0,<27.0.0`) and `isort`.
- **Non-Provider nature**: `proviso` is a package requirements resolution tool, not a DNS provider. It does not implement DNS synchronization or DNS record classes.
