import asyncio
import sys

from alfred.contracts import Task
from alfred.worker.handlers import code


def test_calc_runs_script_with_running_python(tmp_path, monkeypatch):
    async def fake_complete(prompt, cfg):
        return "```python\nprint('15% of 240 =', 240 * 0.15)\n```"

    monkeypatch.setattr(code.llm, "complete", fake_complete)
    real_exec = asyncio.create_subprocess_exec
    programs = []

    async def spy_exec(program, *args, **kwargs):
        programs.append(program)
        return await real_exec(program, *args, **kwargs)

    monkeypatch.setattr(code.asyncio, "create_subprocess_exec", spy_exec)
    cfg = {"core": {"artifact_dir": str(tmp_path)}}
    task = Task(capability="calc.engineering", prompt="15 percent of 240")
    result = asyncio.run(code.calc_engineering(task, cfg))
    assert result.ok, result.error
    assert "36.0" in result.summary
    assert programs == [sys.executable]
