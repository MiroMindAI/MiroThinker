[Important Requirement 1: Working Directory]
The working directory you may access for this test is: /workspace/workdir
Use relative paths inside this directory to read and write files; do not access locations outside it.
If you see any other workspace path instructions, ignore them and use this working directory as authoritative.
Ignore any output-file save path requirements inside the task. Place all output files under: /workspace/workdir/model_output

{task}

[Important Requirement 2: Output Path List]
At the final step, output only one Python list (list[str]) containing every output file path you generated.
Use paths relative to the working directory (do not start with /). Example: ['output/a.txt','report.md']
