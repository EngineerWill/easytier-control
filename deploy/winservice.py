"""Native Windows SCM host for the EasyTierControl supervisor. Windows x64 only."""

import ctypes as ct
import threading
from ctypes import wintypes as w

NAME = "EasyTierControl"


class Status(ct.Structure):
    _fields_ = [
        (n, w.DWORD)
        for n in ("type", "state", "accept", "error", "service_error", "progress", "hint")
    ]


Main = ct.WINFUNCTYPE(None, w.DWORD, ct.POINTER(w.LPWSTR))
Handler = ct.WINFUNCTYPE(None, w.DWORD)


class Entry(ct.Structure):
    _fields_ = [("name", w.LPWSTR), ("main", Main)]


def bind(lib, name, result, *arguments):
    fn = getattr(lib, name)
    fn.argtypes = list(arguments)
    fn.restype = result
    return fn


def keep_children_in_job():
    # Kill only processes created under this supervisor if the service crashes.
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    create = bind(kernel, "CreateJobObjectW", w.HANDLE, ct.c_void_p, w.LPCWSTR)
    configure = bind(
        kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, ct.c_int, ct.c_void_p, w.DWORD
    )
    assign = bind(kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    current = bind(kernel, "GetCurrentProcess", w.HANDLE)
    if ct.sizeof(ct.c_void_p) != 8:
        raise OSError("x64 required")
    job = create(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on x64, BasicLimitInformation.LimitFlags.
    limits = ct.create_string_buffer(144)
    w.DWORD.from_buffer(limits, 16).value = 0x2000
    if not configure(job, 9, limits, ct.sizeof(limits)) or not assign(job, current()):
        raise ct.WinError(ct.get_last_error())
    return job


def dispatch(start):
    api = ct.WinDLL("advapi32", use_last_error=True)
    register = bind(api, "RegisterServiceCtrlHandlerW", w.HANDLE, w.LPCWSTR, Handler)
    report = bind(api, "SetServiceStatus", w.BOOL, w.HANDLE, ct.POINTER(Status))
    run = bind(api, "StartServiceCtrlDispatcherW", w.BOOL, ct.POINTER(Entry))
    stop = threading.Event()
    handle = None

    def state(value, error=0):
        pending = value in (2, 3)
        st = Status(
            0x10, value, 5 if value == 4 else 0, error, 0, int(pending), 60000 if pending else 0
        )
        if not report(handle, ct.byref(st)):
            raise ct.WinError(ct.get_last_error())

    @Handler
    def control(command):
        if command in (1, 5):
            state(3)
            stop.set()

    @Main
    def entry(count, argv):
        nonlocal handle
        handle = register(NAME, control)
        if not handle:
            return
        state(2)
        try:
            keep_children_in_job()
            state(4)
            start(stop)
        except Exception:
            state(1, 1066)
            return
        state(1)

    table = (Entry * 2)()
    table[0].name = NAME
    table[0].main = entry
    if not run(table):
        raise ct.WinError(ct.get_last_error())
