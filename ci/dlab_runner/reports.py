"""Surefire case results resolved to runner selections, and attributed per-selection reports."""
import copy
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path


def collect_surefire(tree_root, modules, destination):
    """Copy each module's TEST-*.xml into destination/MODULE and parse every case."""
    cases = {}
    for module in modules:
        source = Path(tree_root) / module / 'target' / 'surefire-reports'
        target = Path(destination) / module
        for report in sorted(source.glob('TEST-*.xml')) if source.is_dir() else []:
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy2(report, target / report.name)
            root = ET.parse(report).getroot()
            for case in root.iter('testcase'):
                method = case.get('name', '').split('(')[0].split('[')[0].strip()
                key = (module, case.get('classname', ''), method)
                cases.setdefault(key, []).append({'status': case_status(case), 'seconds': float(case.get('time') or 0),
                                                  'element': case})
    return cases


def case_status(case):
    if case.find('failure') is not None or case.find('error') is not None:
        return 'failed'
    if case.find('skipped') is not None:
        return 'skipped'
    return 'passed'


def resolve(expected, observed):
    """Status of one selection from its expected cases; skipped or missing cases are unverified."""
    counts = {'expected': len(expected), 'passed': 0, 'failed': 0, 'skipped': 0, 'missing': 0}
    missing, skipped, failed, seconds = [], [], [], 0.0
    for key in expected:
        runs = observed.get(key)
        if not runs:
            counts['missing'] += 1
            missing.append(key)
            continue
        seconds += sum(run['seconds'] for run in runs)
        statuses = {run['status'] for run in runs}
        if 'failed' in statuses:
            counts['failed'] += 1
            failed.append(key)
        elif statuses == {'skipped'}:
            counts['skipped'] += 1
            skipped.append(key)
        else:
            counts['passed'] += 1
    if not expected:
        return 'error', counts, 'the selection matches zero tests', seconds
    if missing:
        return 'error', counts, 'expected tests did not run: ' + ', '.join(_name(k) for k in missing[:5]), seconds
    if skipped:
        return 'error', counts, ('tests were skipped, so the profile or environment is unverified: '
                                 + ', '.join(_name(k) for k in skipped[:5])), seconds
    if failed:
        return 'failed', counts, 'test failures: ' + ', '.join(_name(k) for k in failed[:5]), seconds
    return 'passed', counts, None, seconds


def _name(key):
    module, name, method = key
    return f'{module}:{name}#{method}'


def write_junit(path, suite_name, expected, observed, properties):
    """A JUnit XML holding exactly this selection's cases, labelled with its attribution."""
    elements = [run['element'] for key in expected for run in observed.get(key, [])]
    failures = sum(1 for e in elements if e.find('failure') is not None)
    errors = sum(1 for e in elements if e.find('error') is not None)
    skipped = sum(1 for e in elements if e.find('skipped') is not None)
    seconds = sum(float(e.get('time') or 0) for e in elements)
    suites = ET.Element('testsuites')
    suite = ET.SubElement(suites, 'testsuite', name=suite_name, tests=str(len(elements)), failures=str(failures),
                          errors=str(errors), skipped=str(skipped), time=f'{seconds:.3f}')
    props = ET.SubElement(suite, 'properties')
    for key, value in sorted(properties.items()):
        ET.SubElement(props, 'property', name=key, value='' if value is None else str(value))
    for element in elements:
        suite.append(copy.deepcopy(element))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suites).write(path, encoding='utf-8', xml_declaration=True)
