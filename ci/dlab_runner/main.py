"""Command line for ci/test-driver, the Decision Lab repository runner for the Java build."""
import argparse
import json
import sys

from common import RunnerError, log


def main(argv=None):
    parser = argparse.ArgumentParser(prog='ci/test-driver', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    discover = commands.add_parser('discover', help='write the revision-specific Java inventory JSON to stdout')
    discover.add_argument('--revision', required=True, help='the tested Git commit')
    execute = commands.add_parser('execute', help='run an execution plan and write the result for this attempt')
    execute.add_argument('--plan', required=True)
    execute.add_argument('--result', required=True)
    args = parser.parse_args(argv)

    if args.command == 'discover':
        from inventory import discover as run_discovery
        try:
            inventory = run_discovery(args.revision)
        except RunnerError as error:
            log(f'error: {error}')
            return 2
        json.dump(inventory, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write('\n')
        return 0 if inventory['complete'] else 3

    from execute import execute as run_execution
    return run_execution(args.plan, args.result)


if __name__ == '__main__':
    sys.exit(main())
