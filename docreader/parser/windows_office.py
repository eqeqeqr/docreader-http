"""Network-free Windows native conversion using an AppContainer and a kill-on-close job.

Only the disposable work directory is granted write access. No fallback to an
unrestricted process if the host cannot create an AppContainer.
"""

import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

from docreader.parser.archive_limits import MAX_CONVERTED

kernel = c.WinDLL("kernel32", use_last_error=True)
kernel.CreateJobObjectW.restype = w.HANDLE
userenv = c.WinDLL("userenv")
P = c.c_void_p


class _Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", P), ("desktop", P), ("title", P),
        ("position", w.DWORD * 7), ("flags", w.DWORD), ("show", w.WORD),
        ("size", w.WORD), ("extra", P), ("stdin", w.HANDLE), ("stdout", w.HANDLE),
        ("stderr", w.HANDLE), ("attributes", P),
    ]


class _Process(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE),
                ("pid", w.DWORD), ("tid", w.DWORD)]


class _Capabilities(c.Structure):
    _fields_ = [("sid", P), ("capabilities", P), ("count", w.DWORD), ("reserved", w.DWORD)]


def _require(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def _launch(cmd, folder, sid, timeout):
    # No internet, private-network or loopback capabilities. Windows 10+
    # attaches the job atomically at process creation, before any child can run.
    import msvcrt

    size = c.c_size_t()
    kernel.InitializeProcThreadAttributeList(None, 3, 0, c.byref(size))
    attributes = c.create_string_buffer(size.value)
    _require(kernel.InitializeProcThreadAttributeList(attributes, 3, 0, c.byref(size)))
    job = w.HANDLE(kernel.CreateJobObjectW(None, None))
    startup = _Startup(cb=c.sizeof(_Startup), flags=0x100, attributes=c.addressof(attributes))
    proc = _Process()
    try:
        _require(job.value)
        # KILL_ON_JOB_CLOSE requires JOBOBJECT_EXTENDED_LIMIT_INFORMATION.
        limits = (w.DWORD * (36 if c.sizeof(P) == 8 else 28))()
        limits[4] = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _require(kernel.SetInformationJobObject(job, 9, limits, c.sizeof(limits)))
        caps = _Capabilities(sid)
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "SystemDrive", "LANG") if k in os.environ}
        env.update(TEMP=str(folder), TMP=str(folder), USERPROFILE=str(folder),
                   APPDATA=str(folder), LOCALAPPDATA=str(folder),
                   PATH=str(Path(cmd[0]).parent) + ";" + os.environ["SystemRoot"] + "\\System32")
        program = Path(cmd[0]).parent
        if program.joinpath("soffice.bin").is_file():
            env.update(SAL_DISABLE_SKIA="1", SAL_DISABLE_OPENCL="1",
                       SAL_DISABLE_PRINTERLIST="1", SAL_DISABLE_DEFAULTPRINTER="1")
        if program.joinpath("modules/coders").is_dir():
            env.update(MAGICK_HOME=str(program), MAGICK_CONFIGURE_PATH=f"{folder};{program}",
                       MAGICK_CODER_MODULE_PATH=str(program / "modules/coders"))
        if program.joinpath("../share/antiword").is_dir():
            env.update(ANTIWORDHOME=str(program.parent / "share/antiword"), LANG="en_US.UTF-8")
        block = c.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(env.items())))
        with open(os.devnull, "rb") as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            handles = (w.HANDLE * 3)(*(msvcrt.get_osfhandle(f.fileno()) for f in (inp, out, err)))
            startup.stdin, startup.stdout, startup.stderr = handles
            for key, obj in ((0x20009, caps), (0x2000D, job), (0x20002, handles)):
                _require(kernel.UpdateProcThreadAttribute(
                    attributes, 0, key, c.byref(obj), c.sizeof(obj), None, None))
            try:
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                _require(kernel.CreateProcessW(
                    str(cmd[0]), c.create_unicode_buffer(subprocess.list2cmdline(cmd)), None, None,
                    True, 0x08080400, block, str(folder), c.byref(startup), c.byref(proc)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
            result = kernel.WaitForSingleObject(w.HANDLE(proc.process), int(timeout * 1000))
            if result == 258:
                raise RuntimeError("Office conversion timeout")
            _require(result == 0)
            code = w.DWORD()
            _require(kernel.GetExitCodeProcess(w.HANDLE(proc.process), c.byref(code)))
            out.seek(0)
            err.seek(0)
            return out.read(MAX_CONVERTED), err.read(16384), code.value
    finally:
        kernel.DeleteProcThreadAttributeList(attributes)
        if job.value:
            if proc.process:
                kernel.TerminateJobObject(job, 1)
                # Wait for *all* children to release their working directories.
                accounting = (w.DWORD * 12)()
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    if not kernel.QueryInformationJobObject(job, 1, accounting, c.sizeof(accounting), None):
                        break
                    if not accounting[10]:
                        break
                    time.sleep(0.02)
            kernel.CloseHandle(job)
        if proc.process:
            kernel.WaitForSingleObject(w.HANDLE(proc.process), 2000)
            kernel.CloseHandle(w.HANDLE(proc.process))
            kernel.CloseHandle(w.HANDLE(proc.thread))


@contextmanager
def _container():
    name = "DocReader." + uuid.uuid4().hex
    sid = P()
    status = userenv.CreateAppContainerProfile(name, name, name, None, 0, c.byref(sid))
    if status:
        raise OSError(f"AppContainer unavailable: 0x{status & 0xffffffff:08x}")
    try:
        sid_text = w.LPWSTR()
        _require(c.windll.advapi32.ConvertSidToStringSidW(sid, c.byref(sid_text)))
        identity = "*" + sid_text.value
        kernel.LocalFree(sid_text)
        temp = tempfile.TemporaryDirectory()
        try:
            tmp = temp.name
            work = Path(tmp)
            subprocess.run(["icacls", tmp, "/grant", identity + ":(OI)(CI)M"],
                           check=True, capture_output=True)
            subprocess.run(["icacls", tmp, "/setintegritylevel", "(OI)(CI)L"],
                           check=True, capture_output=True)
            # Windows redirects TEMP/TMP for lowbox processes to this subdirectory.
            work = work / "data"
            work.mkdir()
            (work / "Packages" / name.lower() / "AC/Temp").mkdir(parents=True)
            yield work, sid
        finally:
            # Windows can keep the last mapping open briefly after process exit.
            for attempt in range(20):
                try:
                    temp.cleanup()
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
    finally:
        c.windll.advapi32.FreeSid(sid)
        userenv.DeleteAppContainerProfile(name)


def check_sandbox():
    with _container() as (work, sid):
        tool = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
        out, _, code = _launch([str(tool), "/d", "/c", "echo DocReader"], work, sid, 5)
        if code or out.strip() != b"DocReader":
            raise RuntimeError("AppContainer process check failed")


def run_offline(cmd, timeout):
    with _container() as (work, sid):
        args = list(cmd)
        args[0] = str(Path(cmd[0]).resolve())
        target = None
        if "--convert-to" in args:
            source = Path(args[-1])
            ext = args[args.index("--convert-to") + 1].split(":")[0]
            target = Path(args[args.index("--outdir") + 1]) / (source.stem + "." + ext)
            program = Path(args[0]).parent
            worker = Path(__file__).with_name("office_worker.py").read_text(encoding="utf-8")
            args = [str(program / "python.exe"), "-c", worker, str(work / source.name),
                    str(work / ("output." + ext)), ext]
        elif len(args) == 2:
            source = Path(args[1])
            args[1:] = ["-m", "UTF-8.txt", str(work / source.name)]
        elif args[1].startswith("WMF:"):
            # On Windows the WMF reader lives in the EMF module. ImageMagick 7
            # checks both coder names even when the input is explicitly WMF.
            policy = (Path(__file__).with_name("magick") / "policy.xml").read_text(encoding="utf-8")
            (work / "policy.xml").write_text(policy.replace('pattern="WMF"', 'pattern="{WMF,EMF}"'),
                                             encoding="utf-8")
            source, target = Path(args[1][4:]), Path(args[2][4:])
            args[1:] = ["WMF:" + str(work / source.name), "PNG:" + str(work / target.name)]
        elif args[1] == "--output":
            source, target = Path(args[3]), Path(args[2])
            args[2:] = [str(work / target.name), str(work / source.name)]
        else:
            raise RuntimeError("Unsupported native conversion")
        shutil.copyfile(source, work / source.name)
        result = _launch(args, work, sid, timeout)
        if result[2] == 0 and target is not None:
            output = work / ("output." + ext if "--convert-to" in cmd else target.name)
            if (output.is_file() and not output.is_symlink()
                    and output.stat().st_size <= MAX_CONVERTED):
                shutil.copyfile(output, target)
        return result
