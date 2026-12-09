# ORCA molecular workflow examples

The four subdirectories call the same workflow entrypoint with one canonical
mode each. They share a small synthetic XYZ structure and JSON configuration.
The methods are illustrative configuration, not package defaults or a claim of
methodological hierarchy.

Inspect an example without launching ORCA. The entrypoint needs an explicit
absolute `PYTHON_BIN`, never a `PATH` lookup; inside the environment,
`python -c 'import sys; print(sys.executable)'` prints the path to use:

```sh
PYTHON_BIN=/absolute/environment/bin/python ./examples/molecular/orca/opt_freq_sp/run.sh --plan
```

Run it only after making `orca` available on `PATH` or setting `ORCA_EXE` to
your own licensed installation:

```sh
PYTHON_BIN=/absolute/environment/bin/python ORCA_EXE=/path/to/orca \
  ./examples/molecular/orca/opt_freq_sp/run.sh
```

The examples never include or download ORCA itself.
