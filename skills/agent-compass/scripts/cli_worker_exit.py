"""Run one CLI worker and keep its exit code: `cli_worker_exit.py <exit file> <argv...>`.

roll.cli starts a CLI worker through this wrapper, with the worker's stdin, stdout and stderr, so the code the worker
exits with outlives roll's own process: the registry reads it back when it sees the wrapper end
(dispatch_registry.cli_exit_code) and tells a failed worker from a finished one. The wrapper exits with the worker's
code. A wrapper stopped from outside writes nothing, and its worker is read as ended without a code.
"""
import json
import os
import subprocess
import sys
from pathlib import Path


def main(argv):
    target, command = Path(argv[0]), argv[1:]
    # The worker gets the wrapper's own stdin, stdout and stderr by name: on Windows a child given none, started with no
    # console (roll starts the wrapper with none, and the worker gets none either, not a new window), has none.
    try:
        code = subprocess.call(command, stdin=0, stdout=1, stderr=2,
                               **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))
    except OSError as exc:   # a worker that could not start failed, and says why where its output is read
        sys.stderr.write(f'the worker could not start: {exc}\n')
        code = 127
    partial = target.with_name(target.name + '.partial')
    with open(partial, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump({'code': code}, handle)
    os.replace(partial, target)
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
