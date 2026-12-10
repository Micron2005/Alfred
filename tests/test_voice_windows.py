import subprocess
import sys

from alfred import voice


def test_voice_download_uses_running_python(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(voice.shutil, "which", lambda name: "/bin/piper")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--output_file" in cmd:
            out = cmd[cmd.index("--output_file") + 1]
            with open(out, "wb") as handle:
                handle.write(b"RIFF")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(voice.subprocess, "run", fake_run)
    assert voice.synth_wav("Good evening.") == b"RIFF"
    assert calls[0][:3] == [sys.executable, "-m", "piper.download_voices"]
    assert "python3" not in calls[0]
