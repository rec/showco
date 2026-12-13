"""Read the Python and Rust dependency edges and edit release pins in place."""

import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import tomlkit
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from tomlkit.exceptions import TOMLKitError
from tomlkit.toml_document import TOMLDocument

from . import local_update


def manifests(directory: Path) -> list[Path]:
    paths = [directory / 'pyproject.toml']
    cargo = directory / 'Cargo.toml'
    if cargo.is_file():
        paths.append(cargo)
        for member in read(cargo).get('workspace', {}).get('members', []):
            if '..' in Path(member).parts or Path(member).is_absolute():
                raise ValueError(f'workspace member outside {directory}: {member}')
            paths.extend(sorted(directory.glob(f'{member}/Cargo.toml')))
    return paths


def providers(directory: Path, suspects: list[str]) -> list[str]:
    names = set()
    for path in manifests(directory):
        data = read(path)
        if path.name == 'pyproject.toml':
            for group in requirements(data):
                for entry in group:
                    if isinstance(entry, str):
                        names.add(canonicalize_name(Requirement(entry).name))
        else:
            for dep in crates(data):
                if 'git' in dep:
                    owner, repo = local_update.github_repository(
                        dep['git'], path, 'crate'
                    )
                    if owner == 'rec':
                        names.add(repo)
    return sorted(names.intersection(suspects))


def release_dependencies_current(directory: Path, versions: dict[str, str]) -> bool:
    """Compare released inputs with the internal releases selected for this run."""
    paths = manifests(directory)
    if any(update_manifest(p, versions) != p.read_text() for p in paths):
        return False
    locks = [directory / 'uv.lock']
    if len(paths) > 1:
        locks.append(directory / 'Cargo.lock')
    for path in locks:
        if not path.is_file():
            return False
        for package in tomllib.loads(path.read_text()).get('package', []):
            if path.name == 'uv.lock':
                if (version := versions.get(package['name'])) and (
                    package['version'] != version
                ):
                    return False
                url = package.get('source', {}).get('git', '')
            else:
                source = package.get('source', '')
                url = source.removeprefix('git+') if source.startswith('git+') else ''
            if not url:
                continue
            parsed = urlsplit(url)
            owner, _, repo = parsed.path.strip('/').partition('/')
            if parsed.hostname == 'github.com' and owner == 'rec':
                if (version := versions.get(repo.removesuffix('.git'))) and (
                    parse_qs(parsed.query).get('tag') != [f'v{version}']
                ):
                    return False
    return True


def update_manifest(path: Path, versions: dict[str, str]) -> str:
    data = read(path)
    if path.name == 'pyproject.toml':
        uv = data.get('tool', {}).get('uv', {})
        for name, source in uv.get('sources', {}).items():
            if name in versions:
                if 'path' in source:
                    del source['path']
                    source.pop('editable', None)
                    source['git'] = f'https://github.com/rec/{name}.git'
                pin(source, versions[name])
        for group in requirements(data):
            for i, value in enumerate(group):
                if not isinstance(value, str):
                    continue
                req = Requirement(value)
                if version := versions.get(canonicalize_name(req.name)):
                    replacement = at_release(req, version)
                    if replacement != value:
                        group[i] = replacement
    else:
        for dep in crates(data):
            if 'git' in dep:
                owner, repo = local_update.github_repository(dep['git'], path, 'crate')
                if owner == 'rec' and repo in versions:
                    pin(dep, versions[repo])
    return data.as_string()


def at_release(req: Requirement, version: str) -> str:
    if req.url:
        if not req.url.startswith('git+') or '@' not in req.url.rsplit('/', 1)[-1]:
            raise ValueError(f'unsupported source for {req}')
        req.url = req.url.rsplit('@', 1)[0] + '@v' + version
    else:
        if not req.specifier.contains(version):
            raise ValueError(f'{req} does not accept release {version}')
        bounds = [str(s) for s in req.specifier if s.operator != '>=']
        req.specifier = SpecifierSet(','.join([*bounds, f'>={version}']))
    return str(req)


def read(path: Path) -> TOMLDocument:
    try:
        return tomlkit.parse(path.read_bytes())
    except TOMLKitError as error:
        raise ValueError(f'{path}: {error}') from error


def requirements(data: TOMLDocument) -> Iterator[list[str]]:
    project = data['project']
    yield data.get('build-system', {}).get('requires', [])
    yield project.get('dependencies', [])
    yield from project.get('optional-dependencies', {}).values()
    yield from data.get('dependency-groups', {}).values()
    yield data.get('tool', {}).get('uv', {}).get('override-dependencies', [])


def crates(data: TOMLDocument) -> Iterator[dict[str, str]]:
    for entries in crate_tables(data):
        for value in entries.values():
            if isinstance(value, dict):
                yield cast(dict[str, str], value)


def crate_tables(data: TOMLDocument) -> Iterator[dict[str, object]]:
    for table in [data, data.get('workspace', {}), *data.get('target', {}).values()]:
        for key in ('dependencies', 'dev-dependencies', 'build-dependencies'):
            yield table.get(key, {})


def pin(source: dict[str, str], version: str) -> None:
    for key in ('rev', 'branch'):
        source.pop(key, None)
    if source.get('tag') != f'v{version}':
        source['tag'] = f'v{version}'


def refresh_exact_pins(
    path: Path, text: str, *, resolved: dict[str, str] | None = None
) -> str:
    """Let the resolver choose newer exact pins, then restore exact constraints."""
    data = tomlkit.parse(text)
    if path.name == 'pyproject.toml':
        for group in requirements(data):
            for i, value in enumerate(group):
                if not isinstance(value, str):
                    continue
                req = Requirement(value)
                if len(req.specifier) != 1:
                    continue
                spec = next(iter(req.specifier))
                if spec.operator == '==' and '*' not in spec.version:
                    name = canonicalize_name(req.name)
                    req.specifier = SpecifierSet(
                        f'>={spec.version}'
                        if resolved is None
                        else '==' + resolved_pin(resolved, name)
                    )
                    group[i] = str(req)
    else:
        for table in crate_tables(data):
            for name, value in table.items():
                target, key = (
                    (value, 'version') if isinstance(value, dict) else (table, name)
                )
                constraint = target.get(key)
                if isinstance(constraint, str) and constraint.startswith('='):
                    package = (
                        value.get('package', name) if isinstance(value, dict) else name
                    )
                    target[key] = (
                        '>' + constraint
                        if resolved is None
                        else '=' + resolved_pin(resolved, package)
                    )
    return data.as_string()


def lock_versions(path: Path) -> dict[str, str]:
    versions = {}
    for package in tomllib.loads(path.read_text()).get('package', []):
        if version := package.get('version'):
            name = package['name']
            if name in versions and versions[name] != version:
                versions[name] = ''
            else:
                versions[name] = version
    return versions


def pypi_versions(path: Path, versions: dict[str, str]) -> set[tuple[str, str]]:
    return {
        (p['name'], p['version'])
        for p in tomllib.loads(path.read_text()).get('package', [])
        if p['name'] in versions
        and urlsplit(p.get('source', {}).get('registry', '')).hostname
        in {'pypi.org', 'pypi.python.org'}
    }


def resolved_pin(resolved: dict[str, str], name: str) -> str:
    if not (version := resolved.get(name)):
        raise ValueError(f'no unique resolved version for {name}')
    return version
