"""Whether the host ends a command's processes with the command (Windows job objects).

A host may run each command in a job that kills its processes when the job closes and lets none leave (Antigravity,
flags 0x2000, measured 2026-11-21 and 2026-11-25): a detached child the command starts dies when the command returns.
Other hosts allow explicit breakaway (flags 0x2800: KILL_ON_JOB_CLOSE | BREAKAWAY_OK without SILENT_BREAKAWAY_OK): a
detached child survives only when started with CREATE_BREAKAWAY_FROM_JOB (0x01000000).
Windows shows a process only the innermost job it is in, so a job that does not kill on close may sit inside one that
does. The one thing that can be read for certain is that a child is in no job at all: only then is it known to outlive
the command. A launcher's own job (`py.exe`, a venv or console-script launcher: children leave it silently, flags
0x3000) is left by the children, so a child outside it answers for the next job out.
"""
import os
import subprocess
import sys

BREAKAWAY_OK = 0x0800
SILENT_BREAKAWAY = 0x1000
CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)
ERROR_ACCESS_DENIED = 5
HOPS = 3
_NO_JOB, _UNREADABLE = object(), object()


def _is_breakaway_denied(exc):
    return isinstance(exc, PermissionError) or (
        isinstance(exc, OSError) and getattr(exc, 'winerror', None) == ERROR_ACCESS_DENIED
    )


def popen_breakaway(argv, **kwargs):
    """Start a child process, requesting CREATE_BREAKAWAY_FROM_JOB on Windows so it outlives a host job with
    KILL_ON_JOB_CLOSE | BREAKAWAY_OK (0x2800). When the host job denies breakaway (PermissionError / WinError 5),
    retry once without CREATE_BREAKAWAY_FROM_JOB so restricted hosts still launch normally."""
    if os.name != 'nt':
        return subprocess.Popen(argv, **kwargs)
    base_flags = int(kwargs.get('creationflags') or 0)
    if base_flags & CREATE_BREAKAWAY_FROM_JOB:
        return subprocess.Popen(argv, **kwargs)
    try:
        return subprocess.Popen(argv, **{**kwargs, 'creationflags': base_flags | CREATE_BREAKAWAY_FROM_JOB})
    except OSError as exc:
        if not _is_breakaway_denied(exc):
            raise
        return subprocess.Popen(argv, **{**kwargs, 'creationflags': base_flags})


def direct_interpreter():
    """Use the interpreter itself, not a Windows venv redirector with its own PID and job."""
    if os.name != 'nt' or getattr(sys, 'frozen', False):
        return sys.executable
    return getattr(sys, '_base_executable', None) or sys.executable


def _basic_limits_type():
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):   # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong), ('flags', wintypes.DWORD),
                    ('min_working_set', ctypes.c_size_t), ('max_working_set', ctypes.c_size_t),
                    ('active_processes', wintypes.DWORD), ('affinity', ctypes.c_size_t),
                    ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD)]

    return BasicLimits


def bind_cli_tree():
    """Called once in the Windows CLI wrapper, before it can start any worker. Joining the job ourselves
    makes membership atomic with each child's creation, even when a tree kill misses a new descendant.
    The wrapper alone owns the non-inheritable handle. Leave it open until the OS tears down the process:
    closing it explicitly would terminate the wrapper too, losing its exit status."""
    import ctypes
    from ctypes import wintypes

    class ExtendedLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [('basic', _basic_limits_type()), ('io_counters', ctypes.c_ulonglong * 6),
                    ('memory_limits_and_peaks', ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, no breakaway
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not (
            kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(job)
        raise error


def _own_limits():
    """The limit flags of the innermost job this process is in, `_NO_JOB` outside any job, `_UNREADABLE` when the job
    does not answer."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                 ctypes.c_void_p]
    inside = wintypes.BOOL()
    if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), None, ctypes.byref(inside)):
        return _UNREADABLE
    if not inside.value:
        return _NO_JOB
    BasicLimits = _basic_limits_type()
    limits = BasicLimits()
    if not kernel.QueryInformationJobObject(None, 2, ctypes.byref(limits), ctypes.sizeof(limits), None):
        return _UNREADABLE
    return limits.flags


def ends_children(hops=HOPS):
    """True unless a detached child this command starts (with CREATE_BREAKAWAY_FROM_JOB when the job sets
    BREAKAWAY_OK) is in no job, so that nothing of the host's can end it with the command. A job that keeps its
    children counts as true whatever its own limits say, and so does one that cannot be read: the answer that follows
    (do the step in the foreground) holds either way."""
    if os.name != 'nt':
        return False
    flags = _own_limits()
    if flags is _NO_JOB:
        return False
    if flags is _UNREADABLE or not (flags & (SILENT_BREAKAWAY | BREAKAWAY_OK)):
        return True
    if hops <= 0:
        return True
    # Started without a launcher of its own, or it would sit in a new launcher job and read that one.
    interpreter = direct_interpreter()
    creationflags = subprocess.CREATE_NO_WINDOW
    if not (flags & SILENT_BREAKAWAY):
        creationflags |= CREATE_BREAKAWAY_FROM_JOB
    try:
        answer = subprocess.run([interpreter, str(os.path.abspath(__file__)), str(hops - 1)], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=20, creationflags=creationflags)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return answer.stdout.strip() != 'False'


if __name__ == '__main__':
    print(ends_children(int(sys.argv[1])))
