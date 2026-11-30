"""JDK and Maven toolchains for the runner: a host JDK, or a pinned container image."""
import glob
import os
import re
import shutil
import subprocess
from pathlib import Path

from common import ROOT, RunnerError, log, run_logged

SUPPORTED_JDKS = ('21', '25')
DEFAULT_IMAGES = {'21': 'maven:3.9.13-eclipse-temurin-21-noble', '25': 'eclipse-temurin:25-jdk-noble'}
CONTAINER_M2 = '/root/.m2'
CONTAINER_MAVEN = '/opt/dlab-maven'


def _java_major(java):
    try:
        output = subprocess.run([java, '-version'], capture_output=True, text=True, timeout=60).stderr
    except (OSError, subprocess.TimeoutExpired):
        return None, ''
    match = re.search(r'version "(\d+)', output)
    return (match.group(1) if match else None), output.strip().splitlines()[0] if output.strip() else ''


def _host_jdk_candidates(jdk):
    for key in (f'DLAB_JDK{jdk}_HOME', f'JAVA_HOME_{jdk}_X64', f'JAVA_HOME_{jdk}_ARM64', f'JAVA_HOME_{jdk}_AARCH64'):
        if os.environ.get(key):
            yield os.environ[key]
    if Path('/usr/libexec/java_home').exists():
        found = subprocess.run(['/usr/libexec/java_home', '-v', jdk], capture_output=True, text=True)
        if found.returncode == 0 and found.stdout.strip():
            yield found.stdout.strip()
    yield f'/opt/homebrew/opt/openjdk@{jdk}/libexec/openjdk.jdk/Contents/Home'
    yield f'/usr/local/opt/openjdk@{jdk}/libexec/openjdk.jdk/Contents/Home'
    yield from sorted(glob.glob(f'/usr/lib/jvm/*{jdk}*'))
    if os.environ.get('JAVA_HOME'):
        yield os.environ['JAVA_HOME']


def _host_maven():
    if os.environ.get('DLAB_MAVEN'):
        return os.environ['DLAB_MAVEN']
    found = shutil.which('mvn')
    if found:
        return found
    def version(path):
        found = re.search(r'apache-maven-(\d+)\.(\d+)\.(\d+)', path)
        return tuple(int(part) for part in found.groups()) if found else (0,)

    wrapped = sorted(glob.glob(str(Path.home() / '.m2/wrapper/dists/apache-maven-*/*/bin/mvn')), key=version)
    return wrapped[-1] if wrapped else None


def _m2_home():
    return Path(os.environ.get('DLAB_M2', str(Path.home() / '.m2')))


class Toolchain:
    """Runs Maven and Java for one JDK major version, on the host or in a container."""

    def __init__(self, jdk, mode, java_home=None, maven=None, image=None, maven_home=None):
        self.jdk, self.mode = jdk, mode
        self.java_home, self.maven, self.image, self.maven_home = java_home, maven, image, maven_home
        self.version_line = ''

    # -- resolution -----------------------------------------------------------------------------
    @classmethod
    def resolve(cls, jdk):
        if jdk not in SUPPORTED_JDKS:
            raise RunnerError(f'unsupported JDK {jdk}; supported: {", ".join(SUPPORTED_JDKS)}')
        mode = os.environ.get('DLAB_TOOLCHAIN', 'auto')
        if mode not in ('auto', 'host', 'docker'):
            raise RunnerError('DLAB_TOOLCHAIN must be auto, host or docker')
        problems = []
        if mode in ('auto', 'host'):
            maven = _host_maven()
            for home in _host_jdk_candidates(jdk):
                java = Path(home, 'bin', 'java')
                if java.exists():
                    major, line = _java_major(str(java))
                    if major == jdk and maven:
                        chain = cls(jdk, 'host', java_home=str(Path(home).resolve()), maven=maven)
                        chain.version_line = line
                        return chain
            problems.append(f'no host JDK {jdk} with Maven (set DLAB_JDK{jdk}_HOME and DLAB_MAVEN)')
        if mode in ('auto', 'docker') and shutil.which('docker'):
            image = os.environ.get(f'DLAB_JDK{jdk}_IMAGE', DEFAULT_IMAGES[jdk])
            maven = _host_maven()
            maven_home = os.environ.get('DLAB_MAVEN_HOME') or (str(Path(maven).resolve().parents[1]) if maven else None)
            chain = cls(jdk, 'docker', image=image, maven_home=maven_home)
            major, line = chain._probe_container()
            if major == jdk:
                chain.version_line = line
                return chain
            problems.append(f'image {image} reports Java {major or "unknown"}')
        elif mode == 'docker':
            problems.append('docker is not available')
        raise RunnerError(f'JDK {jdk} toolchain unavailable: ' + '; '.join(problems))

    def _probe_container(self):
        completed = subprocess.run(['docker', 'run', '--rm', self.image, 'java', '-version'],
                                   capture_output=True, text=True, timeout=300)
        match = re.search(r'version "(\d+)', completed.stderr)
        line = completed.stderr.strip().splitlines()[0] if completed.stderr.strip() else ''
        return (match.group(1) if match else None), line

    # -- description ----------------------------------------------------------------------------
    def describe(self):
        record = {'jdk': self.jdk, 'mode': self.mode, 'java': self.version_line}
        if self.mode == 'host':
            record.update(javaHome=self.java_home, maven=self.maven)
        else:
            inspected = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', self.image],
                                       capture_output=True, text=True)
            record.update(image=self.image, imageId=inspected.stdout.strip() or None, mavenHome=self.maven_home)
        return record

    @property
    def m2_repository(self):
        """The Maven local repository as the tool sees it."""
        return f'{CONTAINER_M2}/repository' if self.mode == 'docker' else str(_m2_home() / 'repository')

    # -- execution ------------------------------------------------------------------------------
    def _command(self, program, args, cwd, env):
        if self.mode == 'host':
            return [program, *args], {**os.environ, 'JAVA_HOME': self.java_home, **env}
        command = ['docker', 'run', '--rm', '--network', 'host', '-v', f'{ROOT}:{ROOT}',
                   '-v', f'{_m2_home()}:{CONTAINER_M2}', '-w', str(cwd)]
        if self.maven_home:
            command += ['-v', f'{self.maven_home}:{CONTAINER_MAVEN}:ro']
        for key in sorted(env):
            command += ['-e', key]  # value comes from the docker client's environment, never the command line
        return command + [self.image, program, *args], {**os.environ, **env}

    def mvn(self, args, *, cwd=ROOT, log_path, env=None, secrets=()):
        if self.mode == 'host':
            program = self.maven
        else:
            program = f'{CONTAINER_MAVEN}/bin/mvn' if self.maven_home else 'mvn'
        command, environment = self._command(program, ['-B', '-ntp', '-Dstyle.color=never', *args], cwd, env or {})
        return run_logged(command, log_path, cwd=cwd, env=environment, secrets=secrets)

    def java(self, args, *, cwd=ROOT, log_path, env=None):
        program = str(Path(self.java_home, 'bin', 'java')) if self.mode == 'host' else 'java'
        command, environment = self._command(program, args, cwd, env or {})
        return run_logged(command, log_path, cwd=cwd, env=environment)


_cache = {}


def toolchain(jdk):
    if jdk not in _cache:
        _cache[jdk] = Toolchain.resolve(jdk)
        log(f'JDK {jdk}: {_cache[jdk].mode} ({_cache[jdk].version_line})')
    return _cache[jdk]
