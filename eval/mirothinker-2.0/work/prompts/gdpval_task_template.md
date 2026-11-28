{if reference_files}
## Reference Files Location

The reference files for the task are available in your environment's file system.

Here are their paths:

{reference_files}

{end}
## Completing Your Work

You have up to {max_steps} steps for this task; a step is one assistant message with its tool calls. You cannot interact with the user during the task: make reasonable assumptions when needed and record them in your summary.

In order to complete the task you must use the `deliver_files` tool to submit your work. If you do not use the `deliver_files` tool you will fail this task!

**Required in your `deliver_files` call:**
1. A brief summary of what you accomplished, as its `message`
2. A list of **ABSOLUTE file paths** for the required output files (Do not submit folders).

## Task

Here is the task you need to complete:

{task}

Please begin working on the task now.
