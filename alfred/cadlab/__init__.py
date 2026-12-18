"""The CAD lab: where a model learns to design parts in Onshape.

Nothing here belongs to one model. The ladder of practice parts, the
graders, the lessons and the record of every attempt are plain files, so the
same course trains Alfred's model today and any other model later (the
Micron OS workbench's own models, for one). Each model takes the course on
its own; attempts are recorded under the model's name.

    ladder.py    the practice parts and what each must measure up to
    stl.py       a grader that reads the exported mesh itself (no CAD needed)
    notebook.py  lessons, every attempt, and the export to a training set
    link.py      the Onshape side: write FeatureScript, rebuild, measure, export
    designer.py  one model's attempt at one part: write, run, grade, retry
"""
