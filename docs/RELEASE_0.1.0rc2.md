# Autoformalizer 0.1.0rc2

## Changes since rc1

- The dashboard shows the current Git import stage, elapsed time and recent Lake activity. After an interruption, submitting the same import reuses the verified checkout and completed build products. The workspace appears in the registry after its companion, build and index checks pass.
- Contributions review the requested article first. If it needs revision or clarification, downstream reviews wait. Returning reviewers receive the previous assessment of the same article edition and a list of changed files. Publication still requires every affected article to pass review and its Lean checks.
- Managed builds on Windows and Linux accept a fixed Lean thread count. Opt-in adaptive scheduling starts at one thread and can select two on later matching builds with enough memory. A confirmed memory failure at two threads preserves the build log and triggers one serial retry within the existing cap.
- The native Windows worker uses a Job Object for process-tree cleanup and committed-memory limits. This release includes the Windows integration changes to Git source-byte verification, long paths and build-cache junctions.
- Formalization Viewer is a separate Python package. Autoformalizer can export a revision-pinned Lean Explorer index as a ZIP for the standalone Viewer.

## Installation

Follow the [source installation instructions](../README.md#install) for Autoformalizer with Python 3.11 or newer. For an offline installation with locally built wheels, put the Autoformalizer 0.1.0rc2 and Formalization Viewer 0.1.1 wheels in one directory. On Windows, include the matching `pywin32` and `psutil` wheels. Run `python -m pip install --no-index --find-links . autoformalizer==0.1.0rc2` in the target environment.

To read a released library, [install the standalone Viewer](../README.md#read-a-paper) and open the library checkout. See the [repository companion guide](REPOSITORY_COMPANION.md) for Git bundles and offline installation.

Existing worker policies continue to work. Enable adaptive scheduling by adding `"adaptive_build_threads": true` to the worker policy, with `lean_threads` set to one or omitted. The [README](../README.md#build-threads-on-windows-and-linux) describes the settings and the pinned-companion benchmark.
