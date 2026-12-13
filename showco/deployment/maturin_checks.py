"""Run Cargo checks from the project's installed Python environment."""

import os
import subprocess
import sys
import sysconfig


def main() -> int:
    env = os.environ.copy()
    env['PYO3_PYTHON'] = sys.executable
    env['PYTHONPATH'] = os.pathsep.join(
        dict.fromkeys(sysconfig.get_path(p) for p in ('purelib', 'platlib'))
    )
    for args in (['check'], ['test', '--', '--test-threads=1']):
        command = ['cargo', args[0], '--workspace', '--locked', *args[1:]]
        result = subprocess.run(command, env=env)
        if result.returncode:
            print(f'{command[0]} {command[1]} failed', file=sys.stderr)
            return result.returncode
    return 0


if __name__ == '__main__':
    sys.exit(main())
