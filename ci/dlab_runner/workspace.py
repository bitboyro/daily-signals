"""Source trees, the Maven reactor and build-output fingerprints."""
import io
import re
import shutil
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path

from common import ROOT, WORK, RunnerError, git, read_json, sha256_file, tree_digest, write_json, digest

POM = '{http://maven.apache.org/POM/4.0.0}'
GROUP = 'ro.bitboy'


class Tree:
    """A source tree at one revision: the checkout itself or an extracted `git archive`."""

    def __init__(self, root, revision, kind):
        self.root, self.revision, self.kind = Path(root), revision, kind

    @property
    def cache(self):
        return self.root / 'target' / 'dlab-build-cache'

    def modules(self):
        """Reactor modules in declaration order with their direct in-project dependencies."""
        root_pom = ET.parse(self.root / 'pom.xml').getroot()
        names = [m.text.strip() for m in root_pom.findall(f'{POM}modules/{POM}module')]
        modules = {}
        for name in names:
            pom = ET.parse(self.root / name / 'pom.xml').getroot()
            artifact = pom.findtext(f'{POM}artifactId')
            if artifact != name:
                raise RunnerError(f'module directory {name} has artifactId {artifact}; the runner expects them to match')
            deps = [d.findtext(f'{POM}artifactId') for d in pom.findall(f'{POM}dependencies/{POM}dependency')
                    if d.findtext(f'{POM}groupId') == GROUP]
            modules[name] = sorted(dep for dep in deps if dep in names)
        return modules

    def dirty(self, paths):
        """True when the checkout differs from its revision at the given paths (archives never do)."""
        if self.kind != 'checkout':
            return False
        return bool(git('status', '--porcelain', '--untracked-files=all', '--', *paths, cwd=self.root).strip())

    def object_id(self, path):
        found = git('rev-parse', '--verify', '--quiet', f'{self.revision}:{path}', cwd=ROOT, check=False).strip()
        return found or 'absent'


def checkout(revision):
    return Tree(ROOT, revision, 'checkout')


def archive(revision, label):
    """Extract the revision with `git archive` once and reuse it while it is unchanged."""
    root = WORK / 'trees' / f'{revision[:12]}-{label}'
    marker = root / '.dlab-tree.json'
    if marker.exists() and read_json(marker).get('revision') == revision:
        return Tree(root, revision, 'archive')
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    data = git_bytes('archive', '--format=tar', revision)
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as bundle:
        for member in bundle.getmembers():
            target = (root / member.name).resolve()
            if root.resolve() not in target.parents and target != root.resolve():
                raise RunnerError(f'unsafe archive member {member.name}')
        bundle.extractall(root)
    write_json(marker, {'revision': revision})
    return Tree(root, revision, 'archive')


def git_bytes(*args):
    import subprocess
    completed = subprocess.run(['git', *args], cwd=ROOT, capture_output=True)
    if completed.returncode != 0:
        raise RunnerError(f"git {' '.join(args)} failed: {completed.stderr.decode(errors='replace').strip()}")
    return completed.stdout


# -- build fingerprints ---------------------------------------------------------------------------
OUTPUTS = {'compile': 'target/classes', 'test-classes': 'target/test-classes'}


def fingerprint(tree, module, phase, toolchain_id, upstream):
    """Inputs of a compile or test-compile build; None when the checkout has local changes there."""
    inputs = ['pom.xml', f'{module}/pom.xml', f'{module}/src/main']
    if phase == 'test-classes':
        inputs.append(f'{module}/src/test')
    if tree.dirty(inputs):
        return None
    if any(part is None for part in upstream):
        return None
    record = {'module': module, 'phase': phase, 'toolchain': toolchain_id,
              'inputs': {path: tree.object_id(path) for path in inputs}, 'upstream': list(upstream)}
    return digest(record)


def output_digest(tree, module, phase):
    return tree_digest(tree.root / module / OUTPUTS[phase])


def cached(tree, build_id, inputs):
    """A build is cached when its recorded inputs match and its outputs are byte-identical to the record."""
    record_path = tree.cache / f'{build_id.replace(":", "__")}.json'
    if inputs is None or not record_path.exists():
        return False
    record = read_json(record_path)
    module, phase = record.get('module'), record.get('phase')
    return record.get('inputs') == inputs and module and phase and record.get('outputs') == output_digest(tree, module, phase)


def remember(tree, build_id, module, phase, inputs):
    if inputs is None:
        return
    outputs = output_digest(tree, module, phase)
    if outputs:
        write_json(tree.cache / f'{build_id.replace(":", "__")}.json',
                   {'build': build_id, 'module': module, 'phase': phase, 'inputs': inputs, 'outputs': outputs})


# -- Maven output ---------------------------------------------------------------------------------
SUMMARY = re.compile(r'^\[INFO\] (\S+) [. ]*(SUCCESS|FAILURE|SKIPPED)(?: \[\s*([\d.:]+) (s|min)\])?\s*$')


def reactor_summary(log_path):
    """Module status and duration (ms) from the last reactor summary in a Maven log."""
    statuses, inside = {}, False
    for line in Path(log_path).read_text(encoding='utf-8', errors='replace').splitlines():
        if line.startswith('[INFO] Reactor Summary'):
            statuses, inside = {}, True
            continue
        if inside:
            if line.startswith('[INFO] BUILD') or line.startswith('[INFO] ---'):
                inside = False
                continue
            match = SUMMARY.match(line)
            if match:
                name, status, amount, unit = match.groups()
                statuses[name] = (status, _duration(amount, unit))
    return statuses


def first_error(log_path):
    """The first meaningful [ERROR] line of a Maven log, for build receipts."""
    path = Path(log_path)
    if not path.exists():
        return None
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        if line.startswith('[ERROR]'):
            text = line[len('[ERROR]'):].strip()
            if text and not text.startswith(('->', 'To see the full', 'Re-run Maven', 'For more information', '[Help')):
                return text[:400]
    return None


def _duration(amount, unit):
    if not amount:
        return None
    if unit == 'min':
        minutes, seconds = amount.split(':')
        return int((int(minutes) * 60 + float(seconds)) * 1000)
    return int(float(amount) * 1000)


def sha256_or_none(path):
    return sha256_file(path) if Path(path).is_file() else None
