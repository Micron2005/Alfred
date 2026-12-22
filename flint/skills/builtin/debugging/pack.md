name: debugging
title: Find the wrong line first
when: something fails, crashes, gives a wrong answer, a bug, an error or a traceback to fix
capabilities: code., calc., cad.
only_when_asked: yes

1. Read the whole error. The last line names the problem; the lines above say where.
2. Take one failing input and trace by hand what the code does with it, step by step.
3. Find the first line where the value is wrong. That line is the cause; later lines are symptoms.
4. Change only that. Run the check again.
5. If the result did not change, your cause was wrong. Do not patch the same place again: go back to step 2.
