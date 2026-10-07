#!/usr/bin/env python3
"""Move easyconfigs to new versions of a toolchain (or of any other software).

Every NAME:OLD:NEW mapping is applied to
  - easyconfigs built with toolchain NAME OLD: file name and toolchain spec,
  - the easyconfig of NAME OLD itself: file name and `version = ...`,
  - references to NAME OLD: ('NAME', 'OLD', ...) tuples and {'name': 'NAME',
    'version': 'OLD'} dicts, also when OLD comes from a variable such as
    local_gccver that is used for nothing else.

Modes:
  add      write copies for the new versions next to the old files; only the copies
           get their references updated, the existing easyconfigs stay as they are
  upgrade  rename in place (git mv inside a git checkout, so `git diff` shows exactly
           the content edits) and update references in every easyconfig

At the end it lists what still needs a human: skipped files, easyconfigs whose own
version changed (regenerate their checksums), references it could not rewrite and
lines in changed files that still mention an old version. Works with Python 3.6+.

Example (dry run first):
  bump_easyconfigs.py -n upgrade GCCcore:16.1.0:16.2.0 GCC:16.1.0:16.2.0
"""
import argparse
import ast
import difflib
import os
import re
import subprocess
import warnings
from collections import Counter, defaultdict, namedtuple
from pathlib import Path

Info = namedtuple('Info', 'name version toolchain refs ref_vars')
Action = namedtuple('Action', 'kind src dst text version toolchain')

# Python 3.8+ parses literals as Constant; 3.6/3.7 use Str and Num nodes
LITERAL_ATTR = {'Constant': 'value', 'Str': 's', 'Num': 'n'}
# Fallbacks for easyconfigs that are not valid Python syntax
NAME_VERSION_RE = re.compile(r"""^(name|version)\s*=\s*['"]([^'"]+)['"]""", re.M)
TOOLCHAIN_RE = re.compile(r"""^toolchain\s*=\s*\{\s*['"]name['"]\s*:\s*['"]([^'"]+)['"]\s*,"""
                          r"""\s*['"]version['"]\s*:\s*['"]([^'"]+)['"]""", re.M)
DEP_RE = re.compile(r"""\(\s*['"]([^'"\s]+)['"]\s*,\s*['"]([^'"\s]+)['"]""")
# What gets rewritten:  ('NAME', 'OLD' ...   {'name': 'NAME', 'version': 'OLD' ...   VAR = 'OLD'
TUPLE_REF = r"""(\(\s*['"]%s['"]\s*,\s*['"])%s(?=['"])"""
DICT_REF = r"""(['"]name['"]\s*:\s*['"]%s['"]\s*,\s*['"]version['"]\s*:\s*['"])%s(?=['"])"""
ASSIGNMENT = r"""^(%s\s*=\s*['"])%s(?=['"])"""


def read(path):
    with open(str(path), encoding='utf-8', errors='surrogateescape', newline='') as fh:
        return fh.read()


def write(path, text):
    with open(str(path), 'w', encoding='utf-8', errors='surrogateescape', newline='') as fh:
        fh.write(text)


def literal(node):
    """Value of a string/number literal node on any Python 3 version, else None."""
    attr = LITERAL_ATTR.get(type(node).__name__)
    value = getattr(node, attr, None) if attr else None
    return value if isinstance(value, (str, int, float)) else None


def make_info(name, version, toolchain, refs, ref_vars):
    if toolchain and toolchain[0].lower() in ('system', 'dummy'):
        toolchain = None
    return Info(name, version, tuple(toolchain) if toolchain else None, refs, ref_vars)


def parse_easyconfig(text):
    """Name, version, toolchain and references of an easyconfig, as far as they can be worked out.

    refs are the (name, version) pairs of dependency tuples and toolchain dicts. ref_vars maps
    variables used for nothing but the version of such references to (value, [names]).
    """
    fallback = dict(NAME_VERSION_RE.findall(text))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')  # e.g. invalid escape sequences in shell snippets
            tree = ast.parse(text)
    except (SyntaxError, ValueError):
        match = TOOLCHAIN_RE.search(text)
        return make_info(fallback.get('name'), fallback.get('version'), match and match.groups(),
                         set(DEP_RE.findall(text)), {})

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

    def reference(node):
        """(name, version, version node) of a ('NAME', 'VERSION', ...) tuple or name/version dict."""
        if isinstance(node, ast.Tuple) and len(node.elts) >= 2:
            name_node, version_node = node.elts[:2]
        elif isinstance(node, ast.Dict):
            fields = {resolve(k): v for k, v in zip(node.keys, node.values) if k is not None}
            name_node, version_node = fields.get('name'), fields.get('version')
        else:
            return None
        name, version = resolve(name_node), resolve(version_node)
        if isinstance(name, str) and isinstance(version, str):
            return name, version, version_node
        return None

    toolchain = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            value = resolve(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = value
                    if target.id == 'toolchain':
                        found = reference(node.value)
                        toolchain = found[:2] if found else None

    refs, uses, loads = set(), defaultdict(list), Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loads[node.id] += 1
        found = reference(node)
        if found:
            refs.add(found[:2])
            if isinstance(found[2], ast.Name):
                uses[found[2].id].append(found[0])
    ref_vars = {var: (values[var], names) for var, names in uses.items()
                if var not in ('name', 'version') and loads[var] == len(names)}
    name, version = values.get('name'), values.get('version')
    return make_info(name if isinstance(name, str) else fallback.get('name'),
                     version if isinstance(version, str) else fallback.get('version'),
                     toolchain, refs, ref_vars)


def parse_mappings(specs, parser):
    """NAME:OLD:NEW strings -> {(name, old): new}."""
    mapping = {}
    for spec in specs:
        parts = spec.split(':')
        if len(parts) != 3 or not all(parts) or parts[1] == parts[2]:
            parser.error('invalid mapping %r, expected NAME:OLD:NEW with OLD != NEW' % spec)
        name, old, new = parts
        if mapping.setdefault((name, old), new) != new:
            parser.error('conflicting mappings for %s %s' % (name, old))
    for (name, old), new in mapping.items():
        if (name, new) in mapping:
            parser.error('chained mappings for %s (%s -> %s -> %s), run them one after the other'
                         % (name, old, new, mapping[(name, new)]))
    return mapping


def reference_updater(mapping):
    """Return update(text, info) -> (new text, number of rewritten references)."""
    rules = [(re.compile(template % (re.escape(name), re.escape(old))), new)
             for (name, old), new in mapping.items() for template in (TUPLE_REF, DICT_REF)]

    def update(text, info):
        count = 0
        for regex, new in rules:
            text, n = regex.subn(lambda m: m.group(1) + new, text)
            count += n
        for var, (value, names) in sorted(info.ref_vars.items()):  # e.g. local_gccver = '14.1.0'
            targets = {mapping.get((name, value)) for name in names}
            if len(targets) == 1 and None not in targets:
                new = targets.pop()
                text, n = re.subn(ASSIGNMENT % (re.escape(var), re.escape(value)),
                                  lambda m: m.group(1) + new, text, flags=re.M)
                count += n
        return text, count
    return update


def set_own_version(text, old, new):
    return re.sub(ASSIGNMENT % ('version', re.escape(old)), lambda m: m.group(1) + new, text, flags=re.M)


def stale_lines(text, before, after, mapping, covered):
    """Yield (lineno, line) for lines that still mention the old version of a mapping that applied
    to this easyconfig (its toolchain, its own version or one of its references). If that version
    is also one the file rightly uses (its own, or another dependency's), only lines that name the
    mapped software count, so e.g. ripgrep 14.1.0 is not taken for GCC 14.1.0."""
    applied = {old for name, old in mapping
               if (name, old) in before.refs or (name, old) in ((before.name, before.version), before.toolchain)}
    in_use = {after.version} | {version for name, version in after.refs if (name, version) not in mapping}
    checks = [(re.compile(r'(?<![\w.])%s(?!\w|\.\d)' % re.escape(old)),
               {name.lower() for name, o in mapping if o == old} if old in in_use else None)
              for old in applied]
    for lineno, line in enumerate(text.splitlines(), 1):
        visible = covered.sub('', line) if covered else line
        if any(regex.search(visible) and (names is None or any(n in visible.lower() for n in names))
               for regex, names in checks):
            yield lineno, line


def git(args, cwd):
    try:
        return subprocess.call(['git'] + args, cwd=str(cwd),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    except OSError:  # no git installed
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', choices=('add', 'upgrade'))
    parser.add_argument('mappings', nargs='+', metavar='NAME:OLD:NEW')
    parser.add_argument('-r', '--repo', default='.',
                        help='easyconfig tree to work on (default: current directory)')
    parser.add_argument('-n', '--dry-run', action='store_true', help='only report what would be done')
    parser.add_argument('--diff', action='store_true', help='print a unified diff of every change')
    args = parser.parse_args()
    root = Path(args.repo).expanduser()
    if not root.is_dir():
        parser.error('%s is not a directory' % root)
    mapping = parse_mappings(args.mappings, parser)
    update = reference_updater(mapping)

    def rel(path):
        return str(path.relative_to(root))

    texts = {path: read(path) for path in sorted(root.rglob('*.eb'))}
    infos = {path: parse_easyconfig(text) for path, text in texts.items()}

    # Easyconfigs that get a new file name. Pure toolchain moves claim their new name before
    # version bumps do, so e.g. an existing XZ-5.8.4 beats XZ-5.8.3 being bumped to 5.8.4.
    moves, skipped = [], {}
    for path, info in infos.items():
        tc = info.toolchain
        new_tc = tc and (tc[0], mapping.get(tc, tc[1]))
        if not (info.name and info.version):
            if new_tc != tc:
                skipped[path] = 'could not work out its name/version'
            continue
        new_version = mapping.get((info.name, info.version), info.version)
        if (new_version, new_tc) != (info.version, tc):
            moves.append((new_version != info.version, path, new_version, new_tc))

    actions, claimed = [], {}
    for bumped, path, new_version, new_tc in sorted(moves):
        info = infos[path]
        head = '-'.join((info.name, info.version) + (info.toolchain or ()))
        stem = path.name[:-len('.eb')]
        if not stem.startswith(head):
            skipped[path] = 'file name does not start with %s' % head
            continue
        dst = path.with_name('-'.join((info.name, new_version) + (new_tc or ())) + stem[len(head):] + '.eb')
        if dst in texts or dst in claimed:
            skipped[path] = rel(dst) + (' exists already' if dst in texts
                                        else ' is already the new name of ' + rel(claimed[dst]))
            continue
        claimed[dst] = path
        text = set_own_version(texts[path], info.version, new_version) if bumped else texts[path]
        actions.append(Action('rename' if args.mode == 'upgrade' else 'copy', path, dst,
                              update(text, info)[0], new_version, new_tc))
    moved = set(claimed.values())
    if args.mode == 'upgrade':
        for path, text in texts.items():
            if path not in moved and path not in skipped:
                new_text, count = update(text, infos[path])
                if count:
                    actions.append(Action('update', path, path, new_text, None, None))

    # Check the result: everything that still points at an old version needs a human
    notes = [(path, 0, 'skipped: ' + reason) for path, reason in skipped.items()]
    olds = sorted({old for _, old in mapping}, key=len, reverse=True)
    any_old = re.compile(r'(?<![\w.])(?:%s)(?!\w|\.\d)' % '|'.join(map(re.escape, olds)))
    toolchains = {name for name, _ in mapping} | {i.toolchain[0] for i in infos.values() if i.toolchain}
    after = {} if args.mode == 'add' else {p: i for p, i in infos.items() if p not in moved | set(skipped)}
    for action in actions:
        info = after[action.dst] = parse_easyconfig(action.text)
        if action.kind != 'update':
            if (info.version, info.toolchain) != (action.version, action.toolchain):
                notes.append((action.dst, 0, 'version/toolchain inside the file are still %s %s, fix by hand'
                              % (info.version, '-'.join(info.toolchain or ('system',)))))
            if info.version != infos[action.src].version and 'checksums' in action.text:
                notes.append((action.dst, 0, 'own version changed, regenerate its checksums '
                                             '(eb --inject-checksums=sha256 --force)'))
    # Toolchains referenced with a version that contains an old one (e.g. gcccoreflexiblas
    # 14.3.0-3.4.5, or a sibling toolchain still labelled 2024.14) probably need a mapping too:
    # list those once, not on every line that mentions them
    derived = defaultdict(set)
    for path, info in after.items():
        stale = sorted(ref for ref in info.refs if ref in mapping)
        if stale:
            notes.append((path, 0, 'still references ' + ', '.join(' '.join(ref) for ref in stale)))
        for ref in info.refs:
            if ref[0] in toolchains and ref not in mapping and any_old.search(ref[1]):
                derived[ref].add(path)
    embedded = sorted({version for _, version in derived if version not in olds}, key=len, reverse=True)
    covered = re.compile('|'.join(map(re.escape, embedded))) if embedded else None
    for action in actions:
        for lineno, line in stale_lines(action.text, infos[action.src], after[action.dst], mapping, covered):
            notes.append((action.dst, lineno, 'still mentions an old version: ' + line.strip()[:100]))

    for action in sorted(actions, key=lambda a: a.src):
        print('%-7s %s%s' % (action.kind, rel(action.src),
                             ' -> ' + action.dst.name if action.dst != action.src else ''))
        if args.diff:
            for line in difflib.unified_diff(texts[action.src].splitlines(True), action.text.splitlines(True),
                                             rel(action.src), rel(action.dst)):
                print(line, end='' if line.endswith('\n') else '\n')
    counts = Counter(action.kind for action in actions)
    done = ', '.join('%d %s' % (n, 'copied' if kind == 'copy' else kind + 'd') for kind, n in sorted(counts.items()))
    print('\n%s: %s, %d skipped' % (args.mode, done or 'nothing to do', len(skipped)))
    if notes:
        print('\nNeeds a look:')
        for path, lineno, message in sorted(notes, key=lambda note: (str(note[0]), note[1])):
            print('  %s%s: %s' % (rel(path), ':%d' % lineno if lineno else '', message))
    if derived:
        print('\nToolchains still referenced with a version that contains an old one (map them too?):')
        for (name, version), paths in sorted(derived.items(), key=lambda item: (-len(item[1]), item[0])):
            users = sorted(rel(path) for path in paths)
            print('  %s:%s  (referenced by %d: %s%s)' % (name, version, len(users), ', '.join(users[:2]),
                                                       ', ...' if len(users) > 2 else ''))

    if args.dry_run:
        print('\nDry run, nothing was changed.')
        return
    use_git = args.mode == 'upgrade' and git(['rev-parse', '--is-inside-work-tree'], root)
    for action in actions:
        if action.kind == 'rename' and not (use_git and git(['mv', '--', action.src.name, action.dst.name],
                                                            action.src.parent)):
            os.rename(str(action.src), str(action.dst))
        write(action.dst, action.text)
    if use_git:
        print('\nRenames are staged; `git diff` shows the content changes.')


if __name__ == '__main__':
    main()
