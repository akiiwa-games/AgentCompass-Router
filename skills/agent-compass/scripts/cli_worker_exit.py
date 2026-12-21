"""Run one CLI worker and keep its exit code: `cli_worker_exit.py <exit file> <argv...>`.

roll.cli starts a CLI worker through this wrapper, with the worker's stdin, stdout and stderr, so the code the worker
exits with outlives roll's own process: the registry reads it back when it sees the wrapper end
(dispatch_registry.cli_exit_code) and tells a failed worker from a finished one. The wrapper exits with the worker's
code. It also names the worker's own process (`worker.json` next to the exit file, pid and start time as
dispatch_registry.process_started reads them). On Windows the wrapper owns the worker tree even before this file exists.
A worker still running after its wrapper ends holds its claim until it exits (dispatch_registry.cli_worker_runs).
"""
import json
import os
import subprocess
import sys
from pathlib import Path


def write(target, value):
    partial = target.with_name(target.name + '.partial')
    with open(partial, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(value, handle)
    os.replace(partial, target)


def main(argv):
    target, command = Path(argv[0]), argv[1:]
    sys.path.insert(0, str(Path(__file__).resolve().parent))   # run as a file, isolated (-I) or frozen
    try:
        if os.name == 'nt':
            import host_job
            host_job.bind_cli_tree()   # never launch an unowned worker if the host refuses the job
        # The worker gets the wrapper's own stdin, stdout and stderr by name: on Windows a child given none, started
        # with no console (roll starts the wrapper with none, and the worker gets none either, not a new window), has none.
        worker = subprocess.Popen(command, stdin=0, stdout=1, stderr=2,
                                  **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))
    except OSError as exc:   # a worker that could not start failed, and says why where its output is read
        sys.stderr.write(f'the worker could not start: {exc}\n')
        code = 127
    else:
        import dispatch_registry
        started = dispatch_registry.process_started(worker.pid)
        if started is not None:
            write(target.with_name('worker.json'), {'pid': worker.pid, 'started': started})
        code = worker.wait()
    write(target, {'code': code})
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
