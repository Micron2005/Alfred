# F.L.I.N.T.

**Fast Local Intelligence, No Tethers.** A local-first AI assistant that runs on your own hardware, spreads work across several machines, and asks before it changes anything.

![Flint's control panel](docs/images/panel.jpg)

Flint plans with a language model running on an 8 GB consumer GPU, then hands tasks to whichever machine is best placed to do them: a desktop, a laptop or a Raspberry Pi. By default, no cloud model is involved.

## What's interesting here

- **Distributed task scheduling.** A request becomes a dependency graph of tasks. Workers advertise what they can do over a NATS message bus, and the scheduler scores them on queue depth, CPU load, battery and free VRAM. No machine is hard-coded by name. ([`scheduler.py`](flint/core/scheduler.py), [`planner.py`](flint/core/planner.py))
- **Safe hardware control.** An MQTT bridge passes commands to microcontrollers such as ESP32s. It rejects any actuation without an idempotency key, because a retried "rotate joint 3" moves the arm twice. When given an acknowledgement topic, it reports success only once the device confirms. ([`hardware.py`](flint/worker/handlers/hardware.py))
- **A practice lab where models learn from failure.** Writer, tester, reviewer and fixer agents attempt problems that are graded by tests they never see, including two-link arm inverse kinematics and collision-free arm path planning. Lessons carry over, and passing runs export as training data. ([`cadlab/`](flint/cadlab))
- **CAD with real measurements.** Flint sets driving dimensions in Onshape, then reads mass, volume and inertia back from the model instead of letting the language model guess. ([`cad_onshape.py`](flint/worker/handlers/cad_onshape.py))
- **Permission as architecture.** OS changes and mouse or keyboard control wait for approval. Text Flint reads in files, web pages or messages can never grant permission.
- **Local voice and vision.** Speech recognition, speech synthesis, speaker recognition and screen understanding run on the machine.
- **A quantum experiment.** An optional mode sends small optimization problems to an IBM quantum computer and checks each answer classically. [HYBRID.md](HYBRID.md) covers the results and what quantum does *not* help with.

## How it fits together

```mermaid
flowchart LR
    You([You: text or voice]) --> Core
    subgraph Brain[Main machine]
        Core[Core: planner, memory, approvals] <--> LLM[Local LLM via Ollama]
        Core --> Sched[Scheduler]
    end
    Sched <--> Bus{{NATS bus}}
    Bus <--> Desk[Desktop worker]
    Bus <--> Lap[Laptop worker]
    Bus <--> Pi[Raspberry Pi worker]
    Pi <-->|MQTT| HW[Microcontrollers]
```

## Tech

Python · asyncio · NATS · MQTT · Ollama · SQLite · faster-whisper · Piper · OpenCV · Onshape REST API · Qiskit

The core uses only the standard library. Each worker installs just what its own jobs need.

## Run it

You need Python 3.11+ and [Ollama](https://ollama.com).

```bash
git clone https://github.com/Micron2005/F.L.I.N.T.git flint && cd flint
pip install -r requirements.txt
ollama pull llama3.1:8b-instruct-q4_K_M

./start.sh        # Linux
start.bat         # Windows
```

Then open http://127.0.0.1:8720. If something isn't working, the built-in check says what is missing:

```bash
python run_server.py --config configs/desktop.toml --doctor
```

## Tests

```bash
python -m unittest discover -s tests
```

The suite has about 700 tests and needs no GPU or model.

## Status

In active development. Startup, typed chat and speech recognition are verified on my own Windows PC. Some parts, including the multi-machine and hardware paths, are built but not yet proven on real devices. [DIRECTION.md](DIRECTION.md) tracks which is which.

## More

- [Owner's manual](docs/MANUAL.md): every feature and setup option
- [Direction](DIRECTION.md): architecture rules and build order
- [Speed](SPEED.md): making a local model respond quickly on 8 GB of VRAM
