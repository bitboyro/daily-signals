# Java repository runner for Decision Lab execution plans

`ci/test-driver` is the customer-side runner for `decision-lab execution`. It covers every Java module and every existing Java validation target, including the JDK 25 compatibility leg, the PostgreSQL jobs, the OIDC integration and the nightly mutation runs. It does not change the existing workflows: `mvn -B -ntp verify`, the `java.yml` jobs and the Decision Lab PR workflow behave as before.

```sh
TESTED_SHA="$(git rev-parse HEAD)"
./ci/test-driver discover --revision "$TESTED_SHA" > inventory.json
./ci/test-driver execute --plan plan.json --result result.json
```

`discover` writes the inventory to stdout and logs to stderr. It exits `0` for a complete inventory and `3` for `complete: false`. `execute` always writes the result, exits `0` when everything passed or was cached, `1` on test or build failures, and `2` on runner, provisioning or selection errors.

## What the inventory declares

Discovery compiles the revision once (`mvn test-compile` plus the test classpath) and reflects over the compiled test classes, so the exact-test list is complete for that revision. When the checkout has local Java changes or the revision is not `HEAD`, discovery uses a `git archive` of the revision under `target/dlab/trees/`. The inventory is deterministic: the same revision and runner always give the same digest.

| Part | IDs |
|---|---|
| Modules | `radio-ingestion`, `radio-editorial`, `radio-edition`, `radio-persistence`, `radio-api`, with their `ro.bitboy` dependencies as `dependsOn` |
| Builds | `<module>:compile`, `<module>:test-classes`, `<module>:jdk25-compile`, `<module>:jdk25-test-classes`, and `<module>:mutation-classpath` for the two modules with pitest profiles |
| Exact tests | `<module>:<fully.qualified.Class>#<method>` for every enabled JUnit test except the Keycloak test |
| Suites and batches | `<module>:<ci-job>`, one per module that the CI job touches; members list the exact test IDs |
| Profiles | `pg17` (PostgreSQL 17, `isolation: database`) and `keycloak26` (the pinned Keycloak realm, `isolation: instance`) |

[`ci/java-targets.json`](../../ci/java-targets.json) maps each CI job to its Surefire selector. Discovery checks that selector against the workflow file at the tested revision. If a job's command no longer contains the recorded selector, the inventory is `complete: false`, so Decision Lab falls back to the full pipeline instead of planning from a stale definition. A test that reads an environment variable or system property the runner cannot provision also makes discovery incomplete.

| CI job | Runner targets |
|---|---|
| `java-unit` (also `java-unit-matrix` on JDK 21 and `release.yml`) | `<module>:java-unit` |
| `java-unit-matrix` on JDK 25 | `<module>:java-unit-matrix-jdk25`, built and run on JDK 25 |
| `postgres-reference`, `migration-populated` | `<module>:postgres-reference`, `radio-persistence:migration-populated` (`pg17`) |
| `upgrade-smoke` (`container.yml`) | `radio-persistence:upgrade-smoke` (`pg17` plus the v0.2.0 state fixture) |
| `oidc-integration` | `radio-api:oidc-integration`, a batch: Keycloak, the realm import, token minting and the test run as one unit |
| `authorization-matrix` (`security.yml`) and the single-purpose `java.yml` jobs | `<module>:<job>`, for example `radio-edition:schedule-test` |
| `editorial-mutation` (`nightly.yml`) | `radio-editorial:mutation`, `radio-api:audit-mutation` (pitest batches) |

## How execute runs a plan

- **Checks first.** The plan digest, revision, repository and inventory digest must match the checkout and this runner. Each selection must name a target, kind, module, profile, isolation and service group that the inventory supports. Unknown IDs, unsupported profiles and selections that resolve to zero tests are `error` receipts.
- **Builds.** Requested builds run as one Maven invocation per JDK and phase. A build is `cached` only when its recorded inputs (Git objects for its sources and POMs, the toolchain and its upstream builds) and its output bytes match. Local changes in a module disable caching for it. JDK 25 builds use their own archive of the revision so their classes never mix with the JDK 21 output.
- **Tests.** Selections without a service share one Surefire invocation per JDK, and a test requested by both a suite and an exact selection runs once. Each PostgreSQL selection gets its own database (`CREATE DATABASE` per lease) on its group's server, and the Keycloak batch gets its own instance. Results are resolved per requested ID from the Surefire XML. A case that is missing or skipped makes the selection `error`, because the profile or environment was not verified; a test failure makes it `failed`.
- **Coverage.** The project's JaCoCo `prepare-agent` setup stays in use. A JUnit Platform listener in `ci/java` splits the agent's data per test, so every selection's JaCoCo report contains exactly its own cases even when it shared a JVM.

## Artifacts and attribution

Everything for one attempt is under `target/dlab/runs/<runId>/<attemptId>/<planId prefix>/`, or under `$DLAB_ARTIFACTS_DIR` when set:

- `selections/<n>-<target>@<profile>/junit.xml`: this selection's Surefire cases, with `dlab.revision`, `dlab.planId`, `dlab.runId`, `dlab.attemptId`, `dlab.target`, `dlab.profile` and `dlab.invocation` properties.
- `selections/.../coverage/jacoco.xml` and `jacoco.exec`: this selection's coverage.
- `selections/.../coverage.json`: coverage evidence for `decision-lab execution archive --coverage-evidence`, naming the revision, run, attempt, target and profile.
- `invocations/<id>/`: the raw Surefire reports, Maven log and per-test execution data.
- `builds/*.log`, `result.json`, and `manifest.json` with SHA-256 digests of every file.

The run and attempt IDs come from `DLAB_RUN_ID` and `DLAB_ATTEMPT_ID`, then `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`. A local run gets a unique `local-<timestamp>-<pid>` run ID. Re-executing the same plan under the same run and attempt is refused.

## Toolchains and services

| Variable | Effect |
|---|---|
| `DLAB_TOOLCHAIN` | `auto` (default: host JDK when found, otherwise a container), `host` or `docker` |
| `DLAB_JDK21_HOME`, `DLAB_JDK25_HOME` | Host JDKs. `JAVA_HOME_21_X64` and `JAVA_HOME_25_X64` from `actions/setup-java` are also used. |
| `DLAB_MAVEN`, `DLAB_MAVEN_HOME` | The Maven binary or distribution (mounted into the JDK 25 image) |
| `DLAB_JDK21_IMAGE`, `DLAB_JDK25_IMAGE` | Container images, default `maven:3.9.13-eclipse-temurin-21-noble` and `eclipse-temurin:25-jdk-noble` |
| `DLAB_REPOSITORY_ID` | Overrides the `owner/name` derived from `origin` |

PostgreSQL and Keycloak run in Docker with their ports published on `127.0.0.1`. Containers are removed when their last selection finishes and again at the end of the run. The PostgreSQL server version and the Keycloak image digest are checked before any test uses them. Passwords and the OIDC token are passed to containers through the environment and are never written to logs or artifacts.

## Reproduce locally

From a clean checkout of the tested commit, with Docker and the cached Maven repository:

```sh
export DLAB_TOOLCHAIN=docker
TESTED_SHA="$(git rev-parse HEAD)"
./ci/test-driver discover --revision "$TESTED_SHA" > inventory.json

decision-lab execution plan --inventory inventory.json --full --out full-plan.json
decision-lab execution run --runner ./ci/test-driver --plan full-plan.json --result full-result.json

decision-lab execution plan --inventory inventory.json \
  --select 'radio-ingestion:ro.bitboy.dailysignals.SourceParserFuzzCorpusTest#validUnicodeFixtureRemainsLossless' \
  --select 'radio-persistence:ro.bitboy.dailysignals.persistence.CandidateRepositoryPostgresTest#writesNormalizedCandidatesIdempotentlyWithPendingReviews' \
  --select 'radio-edition:schedule-test' --select 'radio-api:oidc-integration' --out mixed-plan.json
decision-lab execution run --runner ./ci/test-driver --plan mixed-plan.json --result mixed-result.json
decision-lab execution audit --plan mixed-plan.json --result mixed-result.json \
  --reference-plan full-plan.json --reference-result full-result.json --out mixed-audit.json
```

The runner's own checks: `python3 -m unittest discover -s ci/dlab_runner -p 'test_*.py'`.

## Known limits

- Profiles in the Decision Lab contract describe services, so the JDK 25 leg is a separate set of targets rather than a profile. Its members name the JDK 21 exact tests, so the audit treats them as possibly overlapping.
- The Keycloak test is only available through the `oidc-integration` batch, because the realm and its token belong to one Keycloak instance.
- Exact selection is per test method; `@Nested` classes are reported as an incomplete inventory rather than guessed.
- Non-Java steps of mixed jobs (the OpenAPI Python check, Rust contract tests, dual-process smoke tests) are not part of this Java inventory.
- Work runs sequentially in one checkout; independent selections are not yet run in parallel.
- No module declares `pathSelections` yet, so automatic plans select whole affected modules.
