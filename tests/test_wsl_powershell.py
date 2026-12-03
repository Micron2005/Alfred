import asyncio
from unittest import mock

from alfred import wsl

CLIXML = ('#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="x"><Obj S="progress" RefId="0">'
          '<PR N="Record"><AV>Preparing modules for first use.</AV></PR></Obj></Objs>')


class FakeProc:
    def __init__(self, out: bytes, err: bytes, code: int) -> None:
        self._out, self._err, self.returncode = out, err, code

    async def communicate(self):
        return self._out, self._err


def run(out: bytes, err: bytes, code: int):
    async def fake_exec(*args, **kwargs):
        run.args = args
        return FakeProc(out, err, code)
    with mock.patch("asyncio.create_subprocess_exec", fake_exec):
        return asyncio.run(wsl.powershell("[Console]::Out.Write('1920 1200')"))


def test_progress_clixml_on_stderr_is_not_in_output():
    code, out = run(b"1920 1200", CLIXML.encode(), 0)
    assert (code, out) == (0, "1920 1200")


def test_clixml_mixed_into_stdout_is_stripped():
    code, out = run(("Chrome" + CLIXML).encode(), b"", 0)
    assert out == "Chrome"


def test_error_text_kept_on_failure():
    code, out = run(b"", b"Access denied" + CLIXML.encode(), 1)
    assert code == 1 and out == "Access denied"


def test_progress_is_silenced_in_the_script():
    run(b"", b"", 0)
    script = __import__("base64").b64decode(run.args[-1]).decode("utf-16-le")
    assert script.startswith("$ProgressPreference = 'SilentlyContinue'; ")
