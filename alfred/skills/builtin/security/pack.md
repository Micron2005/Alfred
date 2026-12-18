name: security
title: Keep secrets and the machine safe
when: code or a system that handles passwords, keys, files, commands, the network, or a security check of this PC
capabilities: code.write, code.setup, security.check

1. Never write a password, key or token into code. Read it from an environment variable.
2. Never build a shell command from text you were given. Pass a list of arguments; never shell=True.
3. Never turn off certificate checks (verify=False).
4. Don't run eval or exec on outside text, and don't load pickle or yaml from it unsafely.
5. Only touch files inside the folder you were given. Delete nothing you didn't create.
6. When checking a PC, look only. Report each finding with a plain fix; change nothing.
