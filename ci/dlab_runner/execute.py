"""`execute`: run a Decision Lab execution plan and write the result for this attempt."""
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from common import (ROOT, WORK, RunnerError, digest, head_commit, log, millis, now, read_json, repository_id,
                    run_logged, safe_name, sha256_file, write_json)
from inventory import ISOLATION, cached_inventory, helpers
from services import Services
from toolchain import toolchain
import reports
import workspace

PASSING_BUILDS = ('passed', 'cached')
BUILD_PHASES = (('21', 'compile'), ('21', 'test-classes'), ('25', 'compile'), ('25', 'test-classes'), ('21', 'install'))
MAVEN_PHASE = {'compile': 'compile', 'test-classes': 'test-compile', 'install': 'install'}
HELPER = 'ro.bitboy.dailysignals.ci'


def run_identity():
    """Provider run and attempt IDs; a local run gets a fresh, unique run ID."""
    run = os.environ.get('DLAB_RUN_ID') or os.environ.get('GITHUB_RUN_ID') or os.environ.get('CI_PIPELINE_ID')
    attempt = os.environ.get('DLAB_ATTEMPT_ID') or os.environ.get('GITHUB_RUN_ATTEMPT') or os.environ.get('CI_JOB_ID')
    if not run:
        run = 'local-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + f'-{os.getpid()}'
    return run, attempt or '1'


class Execution:
    def __init__(self, plan_path, result_path):
        self.started = time.monotonic()
        self.plan_path, self.result_path = Path(plan_path).resolve(), Path(result_path).resolve()
        self.run_id, self.attempt_id = run_identity()
        self.plan, self.inventory = {}, {}
        self.builds, self.selections = {}, {}
        self.toolchains, self.invocations = {}, []
        self.timing = {'buildsMs': 0, 'provisioningMs': 0, 'testsMs': 0, 'reportsMs': 0}
        self.services = None
        self.artifacts = None

    # -- result ---------------------------------------------------------------------------------
    def result(self):
        plan = self.plan
        builds = [self.builds.get(row.get('id')) or {'id': row.get('id'), 'status': 'error', 'message': 'not executed'}
                  for row in plan.get('builds', []) if isinstance(row, dict)]
        selections = []
        for row in plan.get('selections', []):
            key = (row.get('target'), row.get('profile'))
            selections.append(self.selections.get(key) or {'target': key[0], 'profile': key[1], 'status': 'error',
                                                           'message': 'not executed'})
        return {'version': 1, 'planId': plan.get('planId'), 'repositoryId': plan.get('repositoryId'),
                'revision': plan.get('revision'), 'runId': self.run_id, 'attemptId': self.attempt_id,
                'inventoryDigest': plan.get('inventoryDigest'), 'builds': builds, 'selections': selections,
                'durationMs': millis(self.started), 'finishedAt': now(), 'timing': self.timing,
                'toolchains': self.toolchains, 'services': self.services.describe() if self.services else [],
                'artifacts': str(self.artifacts) if self.artifacts else None}

    def fail_everything(self, message):
        for row in self.plan.get('builds', []):
            if isinstance(row, dict):
                self.builds.setdefault(row.get('id'), {'id': row.get('id'), 'status': 'error', 'message': message})
        for row in self.plan.get('selections', []):
            if isinstance(row, dict):
                key = (row.get('target'), row.get('profile'))
                self.selections.setdefault(key, {'target': key[0], 'profile': key[1], 'status': 'error', 'message': message})

    def write(self):
        result = self.result()
        write_json(self.result_path, result)
        if self.artifacts:
            write_json(self.artifacts / 'result.json', result)
            files = {str(p.relative_to(self.artifacts)): sha256_file(p) for p in sorted(self.artifacts.rglob('*'))
                     if p.is_file() and p.name != 'manifest.json'}
            write_json(self.artifacts / 'manifest.json', {
                'version': 1, 'repositoryId': result['repositoryId'], 'revision': result['revision'],
                'planId': result['planId'], 'runId': self.run_id, 'attemptId': self.attempt_id,
                'invocations': self.invocations, 'toolchains': self.toolchains, 'files': files})
        statuses = [row['status'] for row in result['builds'] + result['selections']]
        log(f'result: {len(result["builds"])} builds, {len(result["selections"])} selections; '
            + ', '.join(f'{s}={statuses.count(s)}' for s in sorted(set(statuses))) + f' -> {self.result_path}')
        if 'error' in statuses:
            return 2
        return 1 if any(s in ('failed', 'skipped') for s in statuses) else 0

    # -- plan checks ----------------------------------------------------------------------------
    def load(self):
        try:
            self.plan = read_json(self.plan_path)
        except (OSError, ValueError) as error:
            self.plan = {}
            raise RunnerError(f'cannot read plan: {error}')
        plan = self.plan
        if not isinstance(plan, dict) or plan.get('version') != 1:
            raise RunnerError('expected a version 1 execution plan')
        if plan.get('planId') != digest({k: v for k, v in plan.items() if k != 'planId'}):
            raise RunnerError('execution plan digest does not match its planId')
        if plan.get('revision') != head_commit():
            raise RunnerError(f'plan revision {plan.get("revision")} is not the checked-out commit {head_commit()}')
        if plan.get('repositoryId') != repository_id():
            raise RunnerError(f'plan is for {plan.get("repositoryId")}, this checkout is {repository_id()}')
        self.inventory = cached_inventory(plan['revision'])
        if not self.inventory.get('complete'):
            raise RunnerError('inventory for this revision is incomplete: ' + '; '.join(self.inventory.get('problems', [])[:3]))
        if digest(self.inventory) != plan.get('inventoryDigest'):
            raise RunnerError('plan was made from a different inventory than this runner discovers for the revision; '
                              'rerun discover and plan')
        base = Path(os.environ.get('DLAB_ARTIFACTS_DIR', WORK / 'runs'))
        self.artifacts = base / safe_name(self.run_id) / safe_name(self.attempt_id) / plan['planId'][:16]
        if self.artifacts.exists():
            artifacts, self.artifacts = self.artifacts, None
            raise RunnerError(f'{artifacts} already exists: this run and attempt already executed the plan; '
                              'use a new DLAB_ATTEMPT_ID')
        self.artifacts.mkdir(parents=True)

    # -- builds ---------------------------------------------------------------------------------
    def tree(self, jdk):
        if jdk == '21':
            return workspace.checkout(self.plan['revision'])
        return workspace.archive(self.plan['revision'], f'jdk{jdk}')

    def chain(self, jdk):
        chain = toolchain(jdk)
        self.toolchains.setdefault(jdk, chain.describe())
        return chain

    def run_builds(self):
        started = time.monotonic()
        definitions = self.inventory['buildTargets']
        requested = []
        for row in self.plan.get('builds', []):
            build = row.get('id')
            if build not in definitions:
                self.builds[build] = {'id': build, 'status': 'error', 'message': 'unknown build target for this revision'}
            else:
                requested.append(build)
        fingerprints = {}
        for jdk, phase in BUILD_PHASES:
            group = [b for b in requested if definitions[b]['jdk'] == jdk and definitions[b]['phase'] == phase]
            if group:
                self.build_group(jdk, phase, group, definitions, fingerprints)
        self.timing['buildsMs'] = millis(started)

    def fingerprint(self, build, definitions, fingerprints, tree, chain):
        if build not in fingerprints:
            row = definitions[build]
            upstream = [self.fingerprint(dep, definitions, fingerprints, tree, chain) for dep in row['requires']]
            identity = [chain.jdk, chain.mode, chain.version_line, chain.image or chain.java_home]
            fingerprints[build] = (workspace.fingerprint(tree, row['module'], row['phase'], identity, upstream)
                                   if row['phase'] in workspace.OUTPUTS else None)
        return fingerprints[build]

    def build_group(self, jdk, phase, group, definitions, fingerprints):
        try:
            chain, tree = self.chain(jdk), self.tree(jdk)
        except RunnerError as error:
            for build in group:
                self.builds[build] = {'id': build, 'status': 'error', 'message': str(error)}
            return
        ready, was_cached = [], {}
        for build in group:
            blocked = [dep for dep in definitions[build]['requires']
                       if self.builds.get(dep, {}).get('status') not in PASSING_BUILDS and dep in self.builds]
            if blocked:
                self.builds[build] = {'id': build, 'status': 'skipped',
                                      'message': f'prerequisite {blocked[0]} is {self.builds[blocked[0]]["status"]}'}
                continue
            inputs = self.fingerprint(build, definitions, fingerprints, tree, chain)
            was_cached[build] = workspace.cached(tree, build, inputs)
            ready.append(build)
        to_run = [b for b in ready if not was_cached[b]]
        statuses, code, elapsed, log_path = {}, 0, 0, None
        if to_run:
            modules = sorted({definitions[b]['module'] for b in to_run})
            log_path = self.artifacts / 'builds' / f'jdk{jdk}-{phase}.log'
            args = ['-pl', ','.join(modules), '-am', MAVEN_PHASE[phase]]
            if phase == 'install':
                args += ['-DskipTests', f'-Dmaven.repo.local={WORK / "m2-mutation"}',
                         f'-Dmaven.repo.local.tail={chain.m2_repository}']
            log(f'build jdk{jdk} {phase}: {", ".join(modules)}')
            code, elapsed = chain.mvn(args, cwd=tree.root, log_path=log_path)
            statuses = workspace.reactor_summary(log_path)
            self.invocations.append({'kind': 'build', 'jdk': jdk, 'phase': phase, 'builds': to_run, 'exitCode': code,
                                     'durationMs': elapsed, 'log': str(log_path.relative_to(self.artifacts))})
        for build in ready:
            module = definitions[build]['module']
            inputs = fingerprints.get(build)
            if was_cached[build] and workspace.cached(tree, build, inputs):
                self.builds[build] = {'id': build, 'status': 'cached', 'durationMs': 0, 'inputs': inputs,
                                      'message': 'recorded inputs and outputs match this plan'}
                continue
            state, duration = statuses.get(module, ('SUCCESS' if code == 0 else 'FAILURE', elapsed))
            status, message = build_status(state, code, workspace.first_error(log_path) if log_path else None)
            receipt = {'id': build, 'status': status, 'durationMs': duration if duration is not None else elapsed,
                       'log': str(log_path.relative_to(self.artifacts)) if log_path else None}
            if status == 'passed' and phase in workspace.OUTPUTS:
                workspace.remember(tree, build, module, phase, inputs)
                receipt['inputs'] = inputs
            if message:
                receipt['message'] = f'{module}: {message}'
            self.builds[build] = receipt

    # -- selections -----------------------------------------------------------------------------
    def prepare(self):
        """Validate each selection against the inventory and turn it into cases plus an environment."""
        targets, groups = self.inventory['targets'], {row['id']: row for row in self.plan.get('serviceGroups', [])}
        prepared = []
        for index, row in enumerate(self.plan.get('selections', [])):
            key = (row.get('target'), row.get('profile'))
            receipt = {'target': key[0], 'profile': key[1]}
            try:
                prepared.append(self.prepare_one(index, row, targets, groups))
            except RunnerError as error:
                self.selections[key] = {**receipt, 'status': 'error', 'message': str(error)}
        return prepared

    def prepare_one(self, index, row, targets, groups):
        target, profile = row.get('target'), row.get('profile')
        definition = targets.get(target)
        if definition is None:
            raise RunnerError('unknown target ID for this revision')
        if row.get('kind') != definition['kind'] or row.get('module') != definition['module']:
            raise RunnerError(f'selection kind/module do not match the inventory ({definition["kind"]} in {definition["module"]})')
        options = definition.get('profiles', ['none'])
        if profile not in options:
            raise RunnerError(f'profile {profile!r} is not supported by this target (supported: {", ".join(options)})')
        isolation = definition.get('isolation') if profile != 'none' else None
        if row.get('isolation') != isolation:
            raise RunnerError(f'isolation {row.get("isolation")!r} does not match the declared {isolation!r}')
        if profile != 'none':
            group = groups.get(row.get('serviceGroup'))
            if not group or group.get('profile') != profile:
                raise RunnerError(f'selection needs a {profile} service group; plan gives {row.get("serviceGroup")!r}')
            if group.get('configuration') != self.inventory['profiles'].get(profile):
                raise RunnerError(f'service group {group["id"]} configuration differs from profile {profile}')
            if profile not in ISOLATION or ISOLATION[profile] != isolation:
                raise RunnerError(f'the runner cannot provision profile {profile} with {isolation} isolation')
        requires = set(row.get('requires', [])) | set(definition['requires'])
        requires.add(self.inventory['modules'][definition['module']]['compile'])
        for build in sorted(requires):
            status = self.builds.get(build, {}).get('status')
            if status is None:
                raise RunnerError(f'prerequisite build {build} is not part of the plan')
            if status not in PASSING_BUILDS:
                raise RunnerError(f'prerequisite build {build} is {status}')
        cases = []
        if definition['kind'] == 'test':
            cases = [split_test(target)]
        elif 'members' in definition:
            cases = [split_test(member) for member in definition['members']]
        elif 'cases' in definition:
            cases = [(definition['module'], *case.split('#', 1)) for case in definition['cases']]
        tool = definition.get('tool', 'surefire')
        if tool == 'surefire' and not cases:
            raise RunnerError('the selection matches zero tests')
        return {'index': index, 'row': row, 'definition': definition, 'cases': cases, 'tool': tool,
                'jdk': definition.get('jdk', '21'), 'fixtures': tuple(definition.get('fixtures', [])),
                'profile': profile, 'group': row.get('serviceGroup')}

    def run_selections(self, prepared):
        batches = {}
        for item in prepared:
            if item['tool'] == 'pitest':
                key = ('pitest', item['index'])
            elif item['profile'] == 'none' and not item['fixtures']:
                key = ('surefire', item['jdk'])  # shared JVMs; per-test coverage keeps attribution exact
            else:
                key = ('lease', item['index'])  # every database or instance lease gets its own invocation
            batches.setdefault(key, []).append(item)
        remaining = {}
        for items in batches.values():
            for item in items:
                if item['group']:
                    remaining[item['group']] = remaining.get(item['group'], 0) + 1
        for key, items in sorted(batches.items(), key=lambda pair: (pair[0][0] != 'surefire', str(pair[0]))):
            if key[0] == 'pitest':
                self.run_pitest(items[0])
            else:
                self.run_surefire(items)
            for item in items:
                if item['group']:
                    remaining[item['group']] -= 1
                    if remaining[item['group']] == 0:
                        self.services.stop(item['group'])

    def record(self, item, status, message=None, **extra):
        row = item['row']
        receipt = {'target': row['target'], 'profile': row['profile'], 'status': status, **extra}
        if message:
            receipt['message'] = message
        self.selections[(row['target'], row['profile'])] = receipt

    def run_surefire(self, items):
        number = len(self.invocations) + 1
        directory = self.artifacts / 'invocations' / f'{number:03d}'
        environment, leases, extra_args = {}, [], []
        provisioning = time.monotonic()
        try:
            chain, tree = self.chain(items[0]['jdk']), self.tree(items[0]['jdk'])
            jar, _ = helpers(self.chain('21'))
            for item in items:
                if item['group']:
                    service = self.services.get(item['group'])
                    values, lease = service.lease(f'dlab_{number}_{item["index"]}')
                    environment.update(values)
                    leases.append((service, lease))
                    item['lease'] = {**lease, 'serviceGroup': item['group']}
            for fixture in sorted({f for item in items for f in item['fixtures']}):
                extra_args.append(self.fixture(fixture, directory))
        except RunnerError as error:
            for service, lease in leases:
                service.release(lease)
            for item in items:
                self.record(item, 'error', str(error))
            return
        self.timing['provisioningMs'] += millis(provisioning)
        expected = sorted({case for item in items for case in item['cases']})
        modules = sorted({case[0] for case in expected})
        by_class = {}
        for _, name, method in expected:
            by_class.setdefault(name, []).append(method)
        selector = ','.join(f'{name}#{"+".join(sorted(methods))}' for name, methods in sorted(by_class.items()))
        for module in tree.modules():
            shutil.rmtree(tree.root / module / 'target' / 'surefire-reports', ignore_errors=True)
            (tree.root / module / 'target' / 'jacoco.exec').unlink(missing_ok=True)
        coverage = directory / 'coverage'
        coverage.mkdir(parents=True, exist_ok=True)
        args = ['-pl', ','.join(modules), '-am', 'test', f'-Dtest={selector}', '-Dsurefire.failIfNoSpecifiedTests=false',
                '-Dmaven.test.failure.ignore=true', f'-Dmaven.test.additionalClasspath={jar}', *extra_args]
        log(f'invocation {number:03d}: {len(expected)} tests for {len(items)} selections on JDK {chain.jdk}'
            + (f' with {", ".join(sorted({i["group"] for i in items if i["group"]}))}' if leases else ''))
        code, elapsed = chain.mvn(args, cwd=tree.root, log_path=directory / 'maven.log',
                                  env={**environment, 'DLAB_COVERAGE_DIR': str(coverage)}, secrets=self.services.secrets())
        self.timing['testsMs'] += elapsed
        for service, lease in leases:
            try:
                service.release(lease)
            except RunnerError as error:
                log(f'lease release failed: {error}')
        observed = reports.collect_surefire(tree.root, modules, directory / 'surefire')
        self.invocations.append({'kind': 'tests', 'id': f'{number:03d}', 'jdk': chain.jdk, 'tree': tree.kind,
                                 'modules': modules, 'tests': len(expected), 'exitCode': code, 'durationMs': elapsed,
                                 'selections': [f'{i["row"]["target"]}@{i["row"]["profile"]}' for i in items],
                                 'leases': [i.get('lease') for i in items if i.get('lease')],
                                 'log': str((directory / 'maven.log').relative_to(self.artifacts))})
        reporting = time.monotonic()
        manifest = [f'M\t{m}\t{tree.root / m / "target" / "classes"}\t{tree.root / m / "src" / "main" / "java"}\t{m}/src/main/java/'
                    for m in tree.modules()]
        for item in items:
            status, counts, message, seconds = reports.resolve(item['cases'], observed)
            if code != 0 and status == 'passed':
                status, message = 'error', f'Maven exited with {code} although every expected test passed'
            elif code != 0 and status == 'error':
                message = f'{message} (Maven exited with {code}; see invocation {number:03d} log)'
            folder = self.selection_dir(item)
            properties = self.attribution(item, f'{number:03d}', chain)
            reports.write_junit(folder / 'junit.xml', item['row']['target'], item['cases'], observed, properties)
            artifacts = {'junit': str((folder / 'junit.xml').relative_to(self.artifacts))}
            if counts['passed'] + counts['failed']:
                manifest.append(f'S\t{folder / "coverage"}')
                for module, name, method in item['cases']:
                    manifest.append(f'E\t{coverage / module / (name + "#" + method + ".exec")}')
                    manifest.append(f'E\t{coverage / module / (name + ".exec")}')
                artifacts['jacoco'] = str((folder / 'coverage' / 'jacoco.xml').relative_to(self.artifacts))
                artifacts['coverageEvidence'] = str((folder / 'coverage.json').relative_to(self.artifacts))
            self.record(item, status, message, durationMs=int(seconds * 1000), cases=counts, invocation=f'{number:03d}',
                        invocationDurationMs=elapsed, artifacts=artifacts, attribution=properties)
        if any(line.startswith('S\t') for line in manifest):
            self.coverage(manifest, items, directory)
        self.timing['reportsMs'] += millis(reporting)

    def coverage(self, manifest, items, directory):
        path = directory / 'coverage-manifest.tsv'
        path.write_text('\n'.join(manifest) + '\n')
        jar, classpath = helpers(self.chain('21'))
        code, _ = self.chain('21').java(['-cp', classpath, f'{HELPER}.CoverageReport', str(path)],
                                        log_path=directory / 'coverage.log')
        for item in items:
            key = (item['row']['target'], item['row']['profile'])
            receipt = self.selections[key]
            folder = self.selection_dir(item)
            covered = folder / 'coverage' / 'covered-paths.txt'
            if 'coverageEvidence' not in receipt.get('artifacts', {}):
                continue
            if code != 0 or not covered.exists():
                receipt['artifacts'].pop('jacoco', None)
                receipt['artifacts'].pop('coverageEvidence', None)
                receipt['coverageMessage'] = f'JaCoCo report failed (exit {code}); see {directory.name}/coverage.log'
                continue
            write_json(folder / 'coverage.json', {
                'version': 1, 'repositoryId': self.plan['repositoryId'], 'source': 'jacoco-per-test',
                'runId': self.run_id, 'attemptId': self.attempt_id, 'revision': self.plan['revision'],
                'target': key[0], 'profile': key[1], 'availableAt': now(),
                'coveredPaths': [line for line in covered.read_text().splitlines() if line]})

    def fixture(self, name, directory):
        if name != 'v0-state':
            raise RunnerError(f'no provisioner for fixture {name}')
        state = directory / 'fixtures' / 'v0-upgrade'
        code, _ = run_logged(
            [os.environ.get('DLAB_PYTHON', 'python3'), str(ROOT / 'tools' / 'upgrade-smoke.py'), '--prepare-state', str(state)],
            directory / 'fixtures.log')
        if code != 0 or not (state / 'state').is_dir():
            raise RunnerError(f'fixture v0-state failed (exit {code}); the v0.2.0 tag must be fetched')
        return f'-Ddaily.signals.v0.state={state / "state"}'

    def run_pitest(self, item):
        number = len(self.invocations) + 1
        directory = self.artifacts / 'invocations' / f'{number:03d}'
        definition = item['definition']
        module = definition['module']
        try:
            chain, tree = self.chain('21'), self.tree('21')
        except RunnerError as error:
            self.record(item, 'error', str(error))
            return
        reports_dir = tree.root / module / 'target' / 'pit-reports'
        shutil.rmtree(reports_dir, ignore_errors=True)
        args = ['-f', f'{module}/pom.xml', f'-P{definition["mavenProfile"]}', 'org.pitest:pitest-maven:mutationCoverage',
                f'-Dmaven.repo.local={WORK / "m2-mutation"}', f'-Dmaven.repo.local.tail={chain.m2_repository}']
        log(f'invocation {number:03d}: pitest {definition["mavenProfile"]} in {module}')
        code, elapsed = chain.mvn(args, cwd=tree.root, log_path=directory / 'maven.log')
        self.timing['testsMs'] += elapsed
        self.invocations.append({'kind': 'pitest', 'id': f'{number:03d}', 'module': module, 'exitCode': code,
                                 'durationMs': elapsed, 'selections': [f'{item["row"]["target"]}@none'],
                                 'log': str((directory / 'maven.log').relative_to(self.artifacts))})
        folder = self.selection_dir(item)
        artifacts = {}
        if reports_dir.is_dir():
            shutil.copytree(reports_dir, folder / 'pit-reports')
            artifacts['pit'] = str((folder / 'pit-reports').relative_to(self.artifacts))
        text = (directory / 'maven.log').read_text(errors='replace')
        summary = re.search(r'>> Generated (\d+) mutations Killed (\d+) \((\d+)%\)', text)
        extra = {'mutations': {'generated': int(summary.group(1)), 'killed': int(summary.group(2)),
                               'score': int(summary.group(3))}} if summary else {}
        if code == 0 and (reports_dir / 'index.html').exists() and summary:
            status, message = 'passed', None
        elif 'is below threshold' in text:
            status, message = 'failed', 'mutation score is below the configured threshold'
        else:
            status, message = 'error', f'pitest did not complete (exit {code}); see invocation {number:03d} log'
        self.record(item, status, message, durationMs=elapsed, invocation=f'{number:03d}', artifacts=artifacts,
                    attribution=self.attribution(item, f'{number:03d}', chain), **extra)

    def selection_dir(self, item):
        row = item['row']
        return self.artifacts / 'selections' / f'{item["index"]:04d}-{safe_name(row["target"])}@{safe_name(row["profile"])}'

    def attribution(self, item, invocation, chain):
        return {'dlab.revision': self.plan['revision'], 'dlab.planId': self.plan['planId'],
                'dlab.repositoryId': self.plan['repositoryId'], 'dlab.runId': self.run_id,
                'dlab.attemptId': self.attempt_id, 'dlab.target': item['row']['target'],
                'dlab.profile': item['row']['profile'], 'dlab.invocation': invocation,
                'dlab.serviceGroup': item['group'], 'dlab.jdk': chain.version_line}


def build_status(state, code, error):
    """Receipt status for one module's build from Maven's reactor state and the first [ERROR] line.

    A compile failure in the module is `failed`. A module Maven never built because something else
    failed first (another module, plugin or dependency resolution, the network) is `error`, because
    the build itself was not evaluated.
    """
    if state == 'SUCCESS':
        return 'passed', None
    detail = error or f'Maven exited with {code}'
    if state == 'FAILURE' and error and ('COMPILATION ERROR' in error or 'Compilation failure' in error
                                         or 'compilation failure' in error.lower()):
        return 'failed', detail
    if state == 'FAILURE':
        return 'error', f'build failed before it could be evaluated: {detail}'
    return 'error', f'not built because the Maven build stopped earlier: {detail}'


def split_test(test_id):
    module, _, rest = test_id.partition(':')
    name, _, method = rest.partition('#')
    if not (module and name and method):
        raise RunnerError(f'{test_id} is not a module-qualified Class#method ID')
    return module, name, method


def execute(plan_path, result_path):
    run = Execution(plan_path, result_path)
    if run.result_path.exists():
        log(f'error: {run.result_path} already exists; use a new result path for this attempt')
        return 2  # never overwrite a previous attempt's result
    try:
        run.load()
        run.services = Services(run.plan.get('serviceGroups', []), safe_name(f'{run.run_id}-{run.attempt_id}')[-40:].lower())
        run.run_builds()
        prepared = run.prepare()
        run.run_selections(prepared)
    except RunnerError as error:
        log(f'error: {error}')
        run.fail_everything(str(error))
    except KeyboardInterrupt:
        run.fail_everything('interrupted')
        raise
    finally:
        if run.services:
            run.services.stop()
    return run.write()
