"""`discover`: the revision-specific Java inventory in Decision Lab's version 1 format."""
import fnmatch
import re
import time
from pathlib import Path

from common import (CI, INVENTORY_VERSION, WORK, RunnerError, definitions, git, head_commit, log, millis, read_json,
                    repository_id, resolve_commit, runner_digest, write_json, digest)
from toolchain import toolchain
import workspace

HELPER_CLASSES = 'ro.bitboy.dailysignals.ci'
DEPENDENCY_PLUGIN = 'org.apache.maven.plugins:maven-dependency-plugin:3.9.0'
# How a test declares the environment it needs; anything else in test sources makes discovery incomplete.
ENVIRONMENT_KEYS = {
    'DAILY_SIGNALS_TEST_DATABASE_URL': 'pg17',
    'DAILY_SIGNALS_TEST_DATABASE_USER': 'pg17',
    'DAILY_SIGNALS_TEST_DATABASE_PASSWORD': 'pg17',
    'OIDC_TEST_ISSUER': 'keycloak26',
    'OIDC_TEST_TOKEN': 'keycloak26',
}
SYSTEM_PROPERTIES = {'daily.signals.v0.state': 'v0-state'}
NEUTRAL_PROPERTIES = {'java.io.tmpdir', 'user.dir', 'user.home', 'line.separator', 'os.name', 'java.version',
                      'file.separator', 'path.separator', 'basedir'}
ISOLATION = {'pg17': 'database', 'keycloak26': 'instance'}
FIXTURES = {'v0-state'}


# -- helper project -------------------------------------------------------------------------------
def helpers(chain):
    """Build ci/java once per source change; returns (jar, runtime classpath as the toolchain sees it)."""
    project = CI / 'java'
    marker = project / 'target' / 'dlab-helpers.json'
    jar = project / 'target' / 'daily-signals-test-driver-1.0.0.jar'
    key = {'sources': workspace.tree_digest(project / 'src'), 'pom': workspace.sha256_file(project / 'pom.xml'),
           'toolchain': [chain.jdk, chain.mode, chain.version_line]}
    if not (marker.exists() and read_json(marker).get('key') == key and jar.exists()):
        code, _ = chain.mvn(['-q', '-f', str(project / 'pom.xml'), 'package'], log_path=WORK / 'logs' / 'helpers.log')
        if code != 0 or not jar.exists():
            raise RunnerError(f'cannot build ci/java helpers; see {WORK / "logs" / "helpers.log"}')
        write_json(marker, {'key': key})
    classpath = (project / 'target' / 'runtime-classpath.txt').read_text().strip()
    return jar, f'{jar}:{classpath}' if classpath else str(jar)


# -- discovery ------------------------------------------------------------------------------------
def source_tree(revision):
    if revision == head_commit():
        tree = workspace.checkout(revision)
        if not tree.dirty(['pom.xml', *[m for m in tree.modules()]]):
            return tree
        log('checkout has local Java changes; discovering from an archive of the revision instead')
    return workspace.archive(revision, 'src')


def discover(revision):
    started = time.monotonic()
    sha = resolve_commit(revision)
    problems = []
    tree = source_tree(sha)
    modules = tree.modules()
    config = definitions()
    chain = toolchain('21')
    jar, helper_cp = helpers(chain)

    log_path = WORK / 'logs' / f'discover-{sha[:12]}.log'
    log_path.unlink(missing_ok=True)
    code, build_ms = chain.mvn(['test-compile', f'{DEPENDENCY_PLUGIN}:build-classpath',
                                '-Dmdep.outputFile=target/dlab-test-classpath.txt', '-Dmdep.includeScope=test'],
                               cwd=tree.root, log_path=log_path)
    discovered = {}
    if code != 0:
        problems.append(f'discovery build failed (exit {code}); see {log_path}')
    else:
        args = [str(WORK / 'discovery' / f'{sha}.json')]
        (WORK / 'discovery').mkdir(parents=True, exist_ok=True)
        for module in modules:
            base = tree.root / module / 'target'
            deps = (base / 'dlab-test-classpath.txt').read_text().strip()
            combined = base / 'dlab-discovery-classpath.txt'
            combined.write_text(f'{base / "classes"}:{deps}' if deps else str(base / 'classes'))
            args += [module, str(base / 'test-classes'), str(combined)]
        code, _ = chain.java(['-cp', helper_cp, f'{HELPER_CLASSES}.DiscoverTests', *args], log_path=log_path)
        if code != 0:
            problems.append(f'test discovery failed (exit {code}); see {log_path}')
        else:
            discovered = read_json(args[0])['modules']

    cases = classify(tree, discovered, problems)
    inventory = build_inventory(sha, tree, modules, config, cases, problems)
    log(f'discovered {sum(1 for t in inventory["targets"].values() if t["kind"] == "test")} exact tests and '
        f'{sum(1 for t in inventory["targets"].values() if t["kind"] != "test")} suites/batches in {millis(started)} ms '
        f'(build {build_ms} ms); complete={inventory["complete"]}')
    cache = WORK / 'inventory' / f'{sha}-{inventory["runner"]["digest"][:16]}.json'
    write_json(cache, inventory)
    return inventory


def classify(tree, discovered, problems):
    """(module, class, method) -> requirement tokens, skipping disabled tests."""
    cases = {}
    for module, found in sorted(discovered.items()):
        problems.extend(f'{module}: {problem}' for problem in found.get('problems', []))
        for name, row in sorted(found['classes'].items()):
            source = tree.root / module / 'src/test/java' / (name.replace('.', '/') + '.java')
            if not source.exists():
                problems.append(f'{module}: no source for test class {name}')
                continue
            text = source.read_text(encoding='utf-8', errors='replace')
            class_needs = needs(row['conditions'], text, f'{module}:{name}', problems)
            if class_needs is None:
                continue
            for method, conditions in sorted(row['methods'].items()):
                method_needs = needs(conditions, '', f'{module}:{name}#{method}', problems)
                if method_needs is not None:
                    cases[(module, name, method)] = sorted(class_needs | method_needs)
    seen = {}
    for module, name, _ in cases:
        if seen.setdefault(name, module) != module:
            problems.append(f'test class {name} exists in {seen[name]} and {module}; exact selection would be ambiguous')
    return cases


def needs(conditions, text, where, problems):
    """Requirement tokens from JUnit conditions and environment reads; None when the test is disabled."""
    tokens = set()
    for condition in conditions:
        kind, _, key = condition.partition(':')
        if kind == 'Disabled':
            return None
        if kind == 'EnabledIfEnvironmentVariable' and key in ENVIRONMENT_KEYS:
            tokens.add(ENVIRONMENT_KEYS[key])
        elif kind == 'EnabledIfSystemProperty' and key in SYSTEM_PROPERTIES:
            tokens.add(SYSTEM_PROPERTIES[key])
        else:
            problems.append(f'{where}: unsupported JUnit condition {condition}')
    for key in re.findall(r'getenv\(\s*"([^"]+)"', text):
        if key in ENVIRONMENT_KEYS:
            tokens.add(ENVIRONMENT_KEYS[key])
        else:
            problems.append(f'{where}: reads environment variable {key}, which the runner cannot provision')
    for key in re.findall(r'getProperty\(\s*"([^"]+)"', text):
        if key in SYSTEM_PROPERTIES:
            tokens.add(SYSTEM_PROPERTIES[key])
        elif key not in NEUTRAL_PROPERTIES:
            problems.append(f'{where}: reads system property {key}, which the runner cannot provision')
    if 'getenv()' in text.replace(' ', ''):
        problems.append(f'{where}: reads the whole environment; requirements cannot be classified')
    return tokens


def test_id(module, name, method):
    return f'{module}:{name}#{method}'


def upstream(modules, roots):
    seen, stack = set(), list(roots)
    while stack:
        module = stack.pop()
        if module not in seen:
            seen.add(module)
            stack.extend(modules[module])
    return seen


def job_block(revision, workflow, job):
    text = git('show', f'{revision}:{workflow}', check=False)
    if not text:
        return None
    lines, block, inside = text.splitlines(), [], False
    for line in lines:
        if re.match(rf'^  {re.escape(job)}:\s*$', line):
            inside = True
            continue
        if inside and re.match(r'^  [A-Za-z0-9_-]+:\s*$', line):
            break
        if inside:
            block.append(line)
    return '\n'.join(block) if inside else None


def select_cases(selector, classes):
    """Resolve a Surefire -Dtest list of simple class names (optionally Class#m1+m2) to cases."""
    chosen, unmatched = set(), []
    for entry in (part.strip() for part in selector.split(',') if part.strip()):
        pattern, _, methods = entry.partition('#')
        wanted = set(methods.split('+')) if methods else None
        hit = False
        for (module, name, method) in classes:
            simple = name.rsplit('.', 1)[-1]
            if fnmatch.fnmatchcase(simple, pattern) and (wanted is None or method in wanted):
                chosen.add((module, name, method))
                hit = True
        if not hit:
            unmatched.append(entry)
    return chosen, unmatched


def build_inventory(sha, tree, modules, config, cases, problems):
    profiles = config['profiles']
    targets, builds = {}, {}
    mutation_modules = {s['module'] for s in config['suites'] if s.get('tool') == 'pitest'}
    inventory_modules = {}
    for module, deps in modules.items():
        inventory_modules[module] = {'paths': [module], 'compile': f'{module}:compile', 'dependsOn': deps}
        builds[f'{module}:compile'] = {'module': module, 'phase': 'compile', 'jdk': '21',
                                       'requires': [f'{dep}:compile' for dep in deps]}
        builds[f'{module}:test-classes'] = {'module': module, 'phase': 'test-classes', 'jdk': '21',
                                            'requires': [f'{module}:compile']}
        builds[f'{module}:jdk25-compile'] = {'module': module, 'phase': 'compile', 'jdk': '25',
                                             'requires': [f'{dep}:jdk25-compile' for dep in deps]}
        builds[f'{module}:jdk25-test-classes'] = {'module': module, 'phase': 'test-classes', 'jdk': '25',
                                                  'requires': [f'{module}:jdk25-compile']}
        if module in mutation_modules:
            builds[f'{module}:mutation-classpath'] = {'module': module, 'phase': 'install', 'jdk': '21',
                                                      'requires': [f'{module}:test-classes']}

    exact = {}
    for (module, name, method), tokens in sorted(cases.items()):
        if 'keycloak26' in tokens:
            continue  # only runnable inside the oidc-integration batch, which owns the realm and token
        row = {'kind': 'test', 'module': module, 'requires': [f'{module}:test-classes']}
        profile = [token for token in tokens if token in ISOLATION]
        if profile:
            row.update(profiles=profile, isolation=ISOLATION[profile[0]])
        fixtures = sorted(set(tokens) & FIXTURES)
        if fixtures:
            row['fixtures'] = fixtures
        exact[(module, name, method)] = test_id(module, name, method)
        targets[test_id(module, name, method)] = row

    for suite in config['suites']:
        origin = f'{suite["workflow"]}#{suite["job"]}'
        block = job_block(sha, suite['workflow'], suite['job'])
        if block is None:
            log(f'{origin} does not exist at {sha[:12]}; suite {suite["id"]} is not part of this revision')
            continue
        evidence = list(suite.get('evidence', [])) + [step['tests'] for step in suite.get('steps', []) if 'tests' in step]
        drift = [item for item in evidence if item not in block]
        if drift:
            problems.append(f'suite {suite["id"]} no longer matches {origin}: missing {drift}')
            continue
        kind = suite.get('kind', 'suite')
        if suite.get('tool') == 'pitest':
            module = suite['module']
            targets[f'{module}:{suite["id"]}'] = {
                'kind': kind, 'module': module, 'requires': [f'{module}:mutation-classpath'], 'tool': 'pitest',
                'mavenProfile': suite['mavenProfile'], 'origin': origin}
            continue
        profile = suite.get('profile')
        environment = ({profile} if profile else set()) | set(suite.get('fixtures', []))
        jdk = suite.get('jdk', '21')
        steps = suite.get('steps') or [{'modules': list(modules), 'am': False, 'all': True}]
        chosen = set()
        for step in steps:
            scope = upstream(modules, step['modules']) if step.get('am') else set(step['modules'])
            pool = {key: tokens for key, tokens in cases.items() if key[0] in scope}
            if suite.get('all') or step.get('all'):
                picked = set(pool)
            else:
                picked, unmatched = select_cases(step['tests'], pool)
                if unmatched:
                    problems.append(f'suite {suite["id"]}: {unmatched} match no test class at this revision')
            chosen |= {key for key in picked if set(pool[key]) <= environment}
        by_module = {}
        for key in chosen:
            by_module.setdefault(key[0], []).append(key)
        if not by_module:
            problems.append(f'suite {suite["id"]} selects no runnable tests at this revision')
        for module, keys in sorted(by_module.items()):
            build = f'{module}:jdk25-test-classes' if jdk == '25' else f'{module}:test-classes'
            row = {'kind': kind, 'module': module, 'requires': [build], 'origin': origin}
            if jdk != '21':
                row['jdk'] = jdk
            if profile:
                row.update(profiles=[profile], isolation=ISOLATION[profile])
            if suite.get('fixtures'):
                row['fixtures'] = sorted(suite['fixtures'])
            if all(key in exact for key in keys):
                row['members'] = sorted(exact[key] for key in keys)
            else:
                row['cases'] = sorted(f'{name}#{method}' for _, name, method in keys)
            targets[f'{module}:{suite["id"]}'] = row

    inventory = {
        'version': INVENTORY_VERSION, 'repositoryId': repository_id(), 'revision': sha,
        'modules': inventory_modules, 'buildTargets': builds,
        'profiles': {key: value for key, value in profiles.items()},
        'targets': targets,
        'runner': {'digest': runner_digest(), 'definitions': 'ci/java-targets.json', 'command': 'ci/test-driver'},
    }
    problems.extend(validate(inventory))
    inventory['problems'] = sorted(set(problems))
    inventory['complete'] = not inventory['problems']
    return inventory


def validate(inventory):
    """The structural checks Decision Lab applies, so a bad inventory is caught at discovery."""
    errors = []
    modules, builds, targets, profiles = (inventory[key] for key in ('modules', 'buildTargets', 'targets', 'profiles'))
    if not targets:
        errors.append('inventory declares no runnable targets')
    for key, row in modules.items():
        if row['compile'] not in builds:
            errors.append(f'{key} compile target missing')
    for key, row in builds.items():
        for required in row.get('requires', []):
            if required not in builds:
                errors.append(f'build {key} requires unknown {required}')
    for key, row in targets.items():
        if row['kind'] not in ('suite', 'batch', 'test') or row['module'] not in modules:
            errors.append(f'target {key} has an invalid kind or module')
        if not set(row['requires']) <= builds.keys():
            errors.append(f'target {key} requires an unknown build')
        options = row.get('profiles', ['none'])
        if not set(options) <= set(profiles) | {'none'}:
            errors.append(f'target {key} has an unknown profile')
        if set(options) - {'none'} and row.get('isolation') not in ('schema', 'database', 'instance'):
            errors.append(f'target {key} must declare isolation')
        for member in row.get('members', []):
            if targets.get(member, {}).get('kind') != 'test':
                errors.append(f'target {key} member {member} is not a declared test')
    return errors


def cached_inventory(revision):
    """The inventory execute resolves targets from: the discover cache for this revision and runner."""
    path = WORK / 'inventory' / f'{revision}-{runner_digest()[:16]}.json'
    if path.exists():
        return read_json(path)
    log('no cached inventory for this revision and runner; discovering')
    return discover(revision)
