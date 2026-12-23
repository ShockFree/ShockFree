"""Chạy một lệnh cùng cả cây tiến trình của nó.

subprocess.run(timeout=...) chỉ dừng tiến trình trực tiếp. Với một bước của sandbox đó là bash; kubectl, helm
hay kind do bash gọi vẫn chạy tiếp. Trên Windows chúng còn giữ file log, nên lần thử sau không chuyển được
thư mục và cả đợt dừng. Ở đây, khi quá hạn hoặc bị ngắt (Ctrl-C), mọi tiến trình con cháu đều bị dừng.

Windows dùng Job Object chứ không dùng `taskkill /T`: bash của MSYS làm đứt quan hệ cha-con khi exec.
Tiến trình được tạo ở trạng thái treo, gắn vào job rồi mới cho chạy, nên không tiến trình cháu nào kịp ra đời
ngoài job.
"""
import os
import signal
import subprocess
import time

KILL_WAIT = 10  # giây chờ hệ điều hành dọn xong cây tiến trình
CREATE_SUSPENDED = 0x4  # cờ của CreateProcess; subprocess không có hằng này


def run_tree(argv, cwd, stdout, timeout):
    """Trả mã thoát. Ném subprocess.TimeoutExpired khi quá hạn, OSError khi không chạy được lệnh."""
    p = subprocess.Popen(argv, cwd=cwd, stdout=stdout, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
                         creationflags=CREATE_SUSPENDED if os.name == "nt" else 0)
    try:
        tree = _WindowsJob(p) if os.name == "nt" else _PosixGroup(p)
    except BaseException:  # ví dụ Ctrl-C: không để lại tiến trình treo
        p.kill()
        p.wait()
        raise
    try:
        return p.wait(timeout)
    except BaseException:
        tree.kill()
        p.kill()
        p.wait()
        raise
    finally:
        tree.close()


class _PosixGroup:
    def __init__(self, p):
        self.pgid = p.pid

    def kill(self):
        try:
            os.killpg(self.pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def close(self):
        pass


class _WindowsJob:
    """Tiến trình con cháu tự động thuộc cùng job. Lệnh kết thúc bình thường thì job không dừng tiến trình nào."""

    def __init__(self, p):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.k32 = k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.c_void_p]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        # Popen đã đóng handle của luồng chính. NtResumeProcess (ntdll) cho cả tiến trình chạy bằng một lệnh trên
        # handle tiến trình sẵn có; cách dùng API có tài liệu là Toolhelp32 phải chụp mọi luồng của máy, lọc theo
        # PID, OpenThread rồi ResumeThread: nhiều bước có thể lỗi hơn. NtResumeProcess không có tài liệu chính thức
        # nhưng ổn định từ Windows XP (psutil cũng dùng).
        nt = ctypes.WinDLL("ntdll")
        nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
        nt.NtResumeProcess.restype = wintypes.LONG
        self.job = k.CreateJobObjectW(None, None)
        # Không gắn được (ví dụ lệnh đã thoát ngay) thì kill() không làm gì; run_tree vẫn dừng tiến trình trực tiếp
        if self.job:
            k.AssignProcessToJobObject(self.job, int(p._handle))
        # Gắn được hay không cũng phải cho chạy
        status = nt.NtResumeProcess(int(p._handle))
        if status < 0 and p.poll() is None:
            self.close()
            raise OSError(f"không cho tiến trình chạy tiếp được: NTSTATUS 0x{status & 0xFFFFFFFF:08X}")

    def _active(self):
        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: 4 số 64 bit, rồi 4 số 32 bit; ActiveProcesses là số 32 bit thứ ba
        class Info(self.ctypes.Structure):
            _fields_ = [("times", self.ctypes.c_int64 * 4), ("counts", self.ctypes.c_uint32 * 4)]
        info = Info()
        ok = self.k32.QueryInformationJobObject(self.job, 1, self.ctypes.byref(info), self.ctypes.sizeof(info), None)
        return info.counts[2] if ok else 0

    def kill(self):
        if not self.job:
            return
        self.k32.TerminateJobObject(self.job, 1)
        deadline = time.monotonic() + KILL_WAIT
        while self._active() and time.monotonic() < deadline:
            time.sleep(0.05)

    def close(self):
        if self.job:
            self.k32.CloseHandle(self.job)
