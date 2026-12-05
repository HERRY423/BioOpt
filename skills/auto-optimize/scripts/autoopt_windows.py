"""Launch a Windows workload suspended so its whole tree inherits one job."""

import ctypes as ct
from ctypes import wintypes as w
import subprocess


def start(argv, cwd, env, stdout, stderr, stack):
    api = ct.WinDLL("kernel32", use_last_error=True)
    def bind(name, result, *args):
        fn = getattr(api, name)
        fn.restype, fn.argtypes = result, args
        return fn
    handle, dword, pointer = w.HANDLE, w.DWORD, ct.c_void_p
    close = bind("CloseHandle", w.BOOL, handle)
    create = bind("CreateJobObjectW", handle, pointer, w.LPCWSTR)
    configure = bind("SetInformationJobObject", w.BOOL, handle, ct.c_int, pointer, dword)
    assign = bind("AssignProcessToJobObject", w.BOOL, handle, handle)
    snapshot = bind("CreateToolhelp32Snapshot", handle, dword, dword)
    first = bind("Thread32First", w.BOOL, handle, pointer)
    next_thread = bind("Thread32Next", w.BOOL, handle, pointer)
    open_thread = bind("OpenThread", handle, dword, w.BOOL, dword)
    resume = bind("ResumeThread", dword, handle)

    class BasicLimits(ct.Structure):
        _fields_ = [("per_process", ct.c_int64), ("per_job", ct.c_int64), ("flags", dword),
                    ("min_ws", ct.c_size_t), ("max_ws", ct.c_size_t), ("active", dword),
                    ("affinity", ct.c_size_t), ("priority", dword), ("scheduling", dword)]
    class ExtendedLimits(ct.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ct.c_uint64 * 6), ("memory", ct.c_size_t * 4)]
    class ThreadEntry(ct.Structure):
        _fields_ = [("size", dword), ("usage", dword), ("tid", dword), ("pid", dword),
                    ("base", w.LONG), ("delta", w.LONG), ("flags", dword)]

    job = create(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    stack.callback(close, job)
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not configure(job, 9, ct.byref(limits), ct.sizeof(limits)):
        raise ct.WinError(ct.get_last_error())
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr, creationflags=0x00000004)
    try:
        if not assign(job, int(process._handle)):
            raise ct.WinError(ct.get_last_error())
        threads = snapshot(4, 0)  # TH32CS_SNAPTHREAD
        if threads == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        try:
            item = ThreadEntry()
            item.size = ct.sizeof(item)
            more = first(threads, ct.byref(item))
            while more:
                if item.pid == process.pid:
                    thread = open_thread(2, False, item.tid)  # THREAD_SUSPEND_RESUME
                    if not thread:
                        raise ct.WinError(ct.get_last_error())
                    try:
                        if resume(thread) == 0xffffffff:
                            raise ct.WinError(ct.get_last_error())
                    finally:
                        close(thread)
                    return process
                more = next_thread(threads, ct.byref(item))
            raise OSError("Cannot locate initial suspended workload thread")
        finally:
            close(threads)
    except BaseException:
        process.kill()
        process.wait()
        raise
