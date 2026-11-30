"""Service groups from the plan: one container per group, leases per selection, verified versions."""
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from common import ROOT, WORK, RunnerError, log, millis


def docker(*args, check=True, timeout=600):
    """Run a docker CLI command and return its stdout."""
    completed = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout)
    if check and completed.returncode != 0:
        raise RunnerError(f"docker {args[0]} failed: {completed.stderr.strip()[-400:]}")
    return completed.stdout.strip()


def published_port(container, port):
    mapping = docker('port', container, f'{port}/tcp').splitlines()[0]
    return int(mapping.rsplit(':', 1)[1])


class Service:
    def __init__(self, group, profile, configuration, tag):
        self.group, self.profile, self.configuration = group, profile, configuration
        self.container = f'dlab-{tag}-{group}'
        self.started_ms = 0
        self.verified = {}
        self.secrets = []

    def stop(self):
        docker('rm', '-f', self.container, check=False)

    def describe(self):
        return {'serviceGroup': self.group, 'profile': self.profile, 'container': self.container,
                'image': self.configuration.get('image'), 'startupMs': self.started_ms, 'verified': self.verified}


class Postgres(Service):
    """A PostgreSQL server; each selection leases its own database (isolation: database)."""
    user = 'daily_signals'

    def start(self):
        started = time.monotonic()
        self.password = secrets.token_hex(16)
        self.secrets.append(self.password)
        subprocess.run(['docker', 'run', '-d', '--rm', '--name', self.container, '-e', f'POSTGRES_USER={self.user}',
                        '-e', 'POSTGRES_PASSWORD', '-e', f'POSTGRES_DB={self.user}', '-p', '127.0.0.1::5432',
                        self.configuration['image']], check=True, capture_output=True, text=True,
                       env={**os.environ, 'POSTGRES_PASSWORD': self.password})
        self.port = published_port(self.container, 5432)
        version = None
        for _ in range(120):
            probe = subprocess.run(['docker', 'exec', self.container, 'psql', '-h', '127.0.0.1', '-U', self.user,
                                    '-d', self.user, '-tAc', 'SHOW server_version'], capture_output=True, text=True)
            if probe.returncode == 0 and probe.stdout.strip():
                version = probe.stdout.strip()
                break
            time.sleep(1)
        if version is None:
            raise RunnerError(f'{self.container} did not accept connections within 120 seconds')
        wanted = self.configuration['version']
        if version.split('.')[0] != wanted:
            raise RunnerError(f'{self.profile} expects PostgreSQL {wanted}, server reports {version}')
        self.verified = {'serverVersion': version, 'port': self.port}
        self.started_ms = millis(started)
        log(f'{self.group}: PostgreSQL {version} on 127.0.0.1:{self.port} ({self.started_ms} ms)')

    def _sql(self, statement):
        completed = subprocess.run(['docker', 'exec', self.container, 'psql', '-h', '127.0.0.1', '-U', self.user,
                                    '-d', self.user, '-v', 'ON_ERROR_STOP=1', '-tAc', statement],
                                   capture_output=True, text=True)
        if completed.returncode != 0:
            raise RunnerError(f'{self.container}: {statement!r} failed: {completed.stderr.strip()}')

    def lease(self, name):
        self._sql(f'CREATE DATABASE "{name}" OWNER {self.user}')
        return {'DAILY_SIGNALS_TEST_DATABASE_URL': f'jdbc:postgresql://127.0.0.1:{self.port}/{name}',
                'DAILY_SIGNALS_TEST_DATABASE_USER': self.user,
                'DAILY_SIGNALS_TEST_DATABASE_PASSWORD': self.password}, {'database': name}

    def release(self, lease):
        self._sql(f'DROP DATABASE IF EXISTS "{lease["database"]}" WITH (FORCE)')


class Keycloak(Service):
    """The pinned Keycloak realm fixture; one instance per selection (isolation: instance)."""

    def start(self):
        started = time.monotonic()
        self.password = secrets.token_hex(16)
        self.secrets.append(self.password)
        image = self.configuration['image']
        subprocess.run(['docker', 'run', '-d', '--rm', '--name', self.container, '-p', '127.0.0.1::8080',
                        '-e', 'KC_BOOTSTRAP_ADMIN_USERNAME=admin', '-e', 'KC_BOOTSTRAP_ADMIN_PASSWORD',
                        '-v', f'{ROOT / "qualification" / "keycloak"}:/opt/keycloak/data/import:ro',
                        image, 'start-dev', '--import-realm'], check=True, capture_output=True, text=True,
                       env={**os.environ, 'KC_BOOTSTRAP_ADMIN_PASSWORD': self.password})
        self.port = published_port(self.container, 8080)
        self.base = f'http://127.0.0.1:{self.port}'
        issuer = f'{self.base}/realms/{self.configuration["realm"]}'
        discovered = None
        for _ in range(240):
            try:
                with urllib.request.urlopen(f'{issuer}/.well-known/openid-configuration', timeout=5) as response:
                    discovered = json.load(response)
                    break
            except (OSError, ValueError):
                time.sleep(1)
        if not discovered or discovered.get('issuer') != issuer:
            raise RunnerError(f'{self.container}: realm {self.configuration["realm"]} not served at {issuer}')
        digests = docker('image', 'inspect', '--format', '{{json .RepoDigests}}', image)
        pinned = image.split('@', 1)[1] if '@' in image else None
        if pinned and pinned not in digests:
            raise RunnerError(f'{self.profile}: running image does not have the pinned digest {pinned}')
        token_file = WORK / 'secrets' / self.container / 'oidc-token'
        token_file.parent.mkdir(parents=True, exist_ok=True)
        fixture = subprocess.run([sys.executable, str(ROOT / 'tools' / 'keycloak-fixture.py'), '--base', self.base,
                                  '--admin-password', self.password, '--token-file', str(token_file)],
                                 capture_output=True, text=True, cwd=ROOT)
        if fixture.returncode != 0:
            raise RunnerError(f'{self.container}: keycloak fixture failed: {fixture.stderr.strip()[-400:]}')
        self.token = token_file.read_text().strip()
        token_file.unlink()
        self.secrets.append(self.token)
        self.issuer = issuer
        self.verified = {'issuer': issuer, 'imageDigest': pinned}
        self.started_ms = millis(started)
        log(f'{self.group}: Keycloak realm at {issuer} ({self.started_ms} ms)')

    def lease(self, name):
        return {'OIDC_TEST_ISSUER': self.issuer, 'OIDC_TEST_TOKEN': self.token}, {'instance': self.container}

    def release(self, lease):
        pass


ENGINES = {'postgres': Postgres, 'keycloak': Keycloak}


class Services:
    """Starts a group's service when its first selection needs it and stops everything at the end."""

    def __init__(self, plan_groups, tag):
        self.plan_groups = {row['id']: row for row in plan_groups}
        self.tag = tag
        self.running = {}
        self.failed = {}

    def get(self, group_id):
        if group_id in self.failed:
            raise RunnerError(self.failed[group_id])
        if group_id not in self.running:
            row = self.plan_groups.get(group_id)
            if row is None:
                raise RunnerError(f'service group {group_id} is not declared in the plan')
            engine = ENGINES.get(row['configuration'].get('engine'))
            if engine is None:
                raise RunnerError(f'no provisioner for engine {row["configuration"].get("engine")}')
            service = engine(group_id, row['profile'], row['configuration'], self.tag)
            try:
                service.start()
            except (RunnerError, subprocess.CalledProcessError, OSError) as error:
                service.stop()
                detail = error.stderr.strip()[-300:] if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
                self.failed[group_id] = f'cannot provision {group_id} ({row["profile"]}): {detail}'
                raise RunnerError(self.failed[group_id])
            self.running[group_id] = service
        return self.running[group_id]

    def secrets(self):
        return [value for service in self.running.values() for value in service.secrets]

    def stop(self, group_id=None):
        for key in ([group_id] if group_id else list(self.running)):
            service = self.running.get(key)
            if service:
                service.stop()

    def describe(self):
        return [service.describe() for service in self.running.values()]
