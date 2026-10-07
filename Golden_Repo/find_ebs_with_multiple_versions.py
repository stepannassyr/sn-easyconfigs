#!/usr/bin/env python3
"""List software that has more than one version in an EasyBuild easyconfig repository.

Name and version are read from each easyconfig; the rest of the file name is
taken as toolchain + versionsuffix, so the same version built with several
toolchains does not count as multiple versions. Each version is annotated with
the number of other easyconfigs that reference it, via a dependency tuple such
as ('XZ', '5.8.4') or a toolchain dict, to help decide whether it can be
removed. Values built from literals, top-level variables, +, % and f-strings
are worked out; EasyBuild templates such as %(pyver)s are not, so treat that
number as a hint. Works with Python 3.6 and newer.
"""
import argparse
import ast
import re
import sys
import warnings
from collections import defaultdict
from pathlib import Path

# Fallbacks for easyconfigs the AST route can't handle
NAME_VERSION_RE = re.compile(r"""^(name|version)\s*=\s*['"]([^'"]+)['"]""", re.M)
DEP_RE = re.compile(r"""\(\s*['"]([^'"\s]+)['"]\s*,\s*['"]([^'"\s]+)['"]""")

# Python 3.8+ parses literals as Constant; 3.6/3.7 use Str and Num nodes
LITERAL_ATTR = {'Constant': 'value', 'Str': 's', 'Num': 'n'}


def version_key(version):
    """Natural sort key, so that 5.8.10 sorts after 5.8.9."""
    return [int(part) if i % 2 else part for i, part in enumerate(re.split(r'(\d+)', version))]


def literal(node):
    """Value of a string/number literal node on any Python 3 version, else None."""
    attr = LITERAL_ATTR.get(type(node).__name__)
    value = getattr(node, attr, None) if attr else None
    return value if isinstance(value, (str, int, float)) else None


def parse_easyconfig(text):
    """Return (name, version, set of (name, version) pairs this easyconfig references)."""
    fallback = dict(NAME_VERSION_RE.findall(text))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')  # e.g. invalid escape sequences in shell snippets
            tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return fallback.get('name'), fallback.get('version'), set(DEP_RE.findall(text))

    values = {}  # top-level variables: name, version, local_*, ... (None if not evaluable)

    def resolve(node):
        """Evaluate literals, known variables, tuples, +, % and f-strings; None if not possible."""
        try:
            value = literal(node)
            if value is not None:
                return value
            if isinstance(node, ast.Name):
                return values.get(node.id)
            if isinstance(node, ast.Tuple):
                items = tuple(resolve(e) for e in node.elts)
                return None if None in items else items
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
                left, right = resolve(node.left), resolve(node.right)
                if left is None or right is None:
                    return None
                return left + right if isinstance(node.op, ast.Add) else left % right
            if isinstance(node, ast.JoinedStr):  # f'{local_major}.0.{local_patch}'
                parts = [resolve(part) for part in node.values]
                return None if None in parts else ''.join(map(str, parts))
            if isinstance(node, ast.FormattedValue):
                value = resolve(node.value)
                spec = resolve(node.format_spec) if node.format_spec else ''
                return None if value is None or spec is None else format(value, spec)
        except Exception:  # e.g. '%(pyver)s' % (...): not something we can evaluate statically
            pass
        return None

    for node in tree.body:
        if isinstance(node, ast.Assign):
            value = resolve(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = value

    refs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Tuple) and len(node.elts) >= 2:  # ('XZ', '5.8.4', ...)
            ref = (resolve(node.elts[0]), resolve(node.elts[1]))
        elif isinstance(node, ast.Dict):  # toolchain = {'name': 'GCCcore', 'version': '16.1.0'}
            fields = {resolve(k): resolve(v) for k, v in zip(node.keys, node.values) if k is not None}
            ref = (fields.get('name'), fields.get('version'))
        else:
            continue
        if all(isinstance(x, str) for x in ref):
            refs.add(ref)
    name, version = values.get('name'), values.get('version')
    return (name if isinstance(name, str) else fallback.get('name'),
            version if isinstance(version, str) else fallback.get('version'), refs)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('repo', nargs='?', default='.',
                        help='directory to scan recursively (default: current directory)')
    parser.add_argument('-t', '--same-toolchain', action='store_true',
                        help='only report versions that share toolchain and versionsuffix')
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='list the easyconfigs that reference each version')
    args = parser.parse_args()
    root = Path(args.repo).expanduser()
    if not root.is_dir():
        parser.error(f'{root} is not a directory')

    groups = defaultdict(lambda: defaultdict(list))  # (name[, toolchain+suffix]) -> version -> files
    referenced_by = defaultdict(set)                 # (name, version) -> files referencing it
    for path in sorted(root.rglob('*.eb')):
        rel = path.relative_to(root)
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError as err:
            print(f'warning: cannot read {rel}: {err}', file=sys.stderr)
            continue
        name, version, refs = parse_easyconfig(text)
        for ref in refs - {(name, version)}:
            referenced_by[ref].add(rel)
        if not (name and version):
            print(f'warning: skipping {rel}: could not determine name/version', file=sys.stderr)
            continue
        stem, prefix = path.name[:-3], f'{name}-{version}'
        if stem.startswith(prefix):  # the rest is toolchain + versionsuffix (which may lack a '-')
            variant = stem[len(prefix):].lstrip('-') or 'system'
        else:
            print(f'warning: file name of {rel} does not match {prefix}', file=sys.stderr)
            variant = stem
        groups[(name, variant) if args.same_toolchain else (name,)][version].append(rel)

    found = 0
    for key in sorted(groups, key=lambda k: [s.lower() for s in k]):
        versions = groups[key]
        if len(versions) < 2:
            continue
        found += 1
        name = key[0]
        print(f'{name}  [{key[1]}]' if args.same_toolchain else name)
        vwidth = max(len(v) for v in versions)
        pwidth = max(len(str(f)) for files in versions.values() for f in files)
        for version in sorted(versions, key=version_key):
            users = sorted(referenced_by.get((name, version), ()))
            for f in versions[version]:
                print(f'    {version:<{vwidth}}  {str(f):<{pwidth}}  (referenced by {len(users)})')
            if args.verbose:
                for user in users:
                    print(f'    {"":<{vwidth}}    <- {user}')
        print()
    what = 'software/toolchain combinations' if args.same_toolchain else 'software packages'
    print(f'{found} {what} with more than one version')


if __name__ == '__main__':
    main()
